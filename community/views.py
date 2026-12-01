"""Member app: the gym and ProFit community feeds."""
from django.db import IntegrityError, transaction
from django.db.models import F
from django.db.models.functions import Greatest
from django.shortcuts import get_object_or_404
from drf_yasg.utils import swagger_auto_schema
from rest_framework import status
from rest_framework.exceptions import PermissionDenied
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import BasePermission
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from member_api.coaching import FEATURE_DISABLED, compress_photo
from member_api.models import MemberAppSettings
from member_api.permissions import IsAppMember
from .feeds import blocked_user_ids, feed, page, visible_posts
from .models import Post, PostComment, PostLike, PostMedia, PostReport, SocialProfile, UserBlock
from .serializers import (
    CommentSerializer, PostSerializer, ReportSerializer, SocialProfileSerializer, SocialProfileUpdateSerializer,
)

TAG = 'Member App - Community'


class CommunityEnabled(BasePermission):
    def has_permission(self, request, view):
        app_settings = MemberAppSettings.for_gym(request.member.gym)
        if not (app_settings.community_feed_enabled or app_settings.public_feed_enabled):
            raise PermissionDenied({'code': FEATURE_DISABLED, 'detail': 'The community feed is turned off for this gym.'})
        request.app_settings = app_settings
        return True


class CommunityView(APIView):
    permission_classes = [IsAppMember, CommunityEnabled]

    def context(self):
        return {'request': self.request}

    def get_post(self, pk):
        return get_object_or_404(visible_posts(self.request.member, self.request.app_settings), pk=pk)


class FeedView(CommunityView):
    @swagger_auto_schema(tags=[TAG], operation_description="?scope=gym|public, ?before=<last post id> for the next page")
    def get(self, request):
        scope = request.query_params.get('scope', Post.GYM)
        if scope not in (Post.GYM, Post.PUBLIC):
            scope = Post.GYM
        posts, next_before = page(feed(request.member, scope, request.app_settings), request.query_params.get('before'))
        return Response({
            'scope': scope,
            'results': PostSerializer(posts, many=True, context=self.context()).data,
            'next_before': next_before,
        })


class PostCreateView(CommunityView):
    parser_classes = [MultiPartParser, FormParser, JSONParser]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'community_post'

    @swagger_auto_schema(tags=[TAG], operation_description="Multipart: text, visibility (gym|public), kind, up to 4 `photos`")
    def post(self, request):
        serializer = PostSerializer(data=request.data, context=self.context())
        serializer.is_valid(raise_exception=True)
        app_settings = request.app_settings
        visibility = serializer.validated_data.get('visibility', Post.GYM)
        if visibility == Post.PUBLIC and not app_settings.public_feed_enabled:
            return Response({'visibility': ['Your gym has not turned on the ProFit community feed.']}, status=status.HTTP_400_BAD_REQUEST)
        if visibility == Post.GYM and not app_settings.community_feed_enabled:
            return Response({'visibility': ['Your gym has not turned on the gym feed.']}, status=status.HTTP_400_BAD_REQUEST)

        photos = serializer.validated_data.pop('_photos', [])
        with transaction.atomic():
            post = serializer.save(
                author=request.user,
                gym=request.member.gym,
                status=Post.PENDING if app_settings.require_post_approval else Post.PUBLISHED,
            )
            for order, content in enumerate(photos):
                media = PostMedia(post=post, order=order)
                media.image.save(content.name, content, save=True)
        SocialProfile.for_member(request.member)
        post = visible_posts(request.member, app_settings).get(pk=post.pk)
        return Response(PostSerializer(post, context=self.context()).data, status=status.HTTP_201_CREATED)


class PostDetailView(CommunityView):
    @swagger_auto_schema(tags=[TAG], operation_description=(
        "A post with its latest 300 comments, oldest first. Each comment has `parent` (null = top level) "
        "and `depth`; build the reply tree from those."
    ))
    def get(self, request, pk):
        post = self.get_post(pk)
        blocked = blocked_user_ids(request.user)
        data = PostSerializer(post, context=self.context()).data
        data['comments'] = CommentSerializer(
            thread_comments(post, blocked), many=True, context={**self.context(), 'blocked_ids': blocked},
        ).data
        return Response(data)

    @swagger_auto_schema(tags=[TAG], operation_description="Delete your own post")
    def delete(self, request, pk):
        post = get_object_or_404(Post, pk=pk, author=request.user)
        for media in post.media.all():
            media.delete()
        post.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


def set_vote(post, user, value):
    """Make `value` (1 up, -1 down, 0 none) the user's vote on the post and keep the counters in step."""
    for _ in range(2):  # a second try covers two requests creating the same vote at once
        try:
            with transaction.atomic():
                vote = PostLike.objects.select_for_update().filter(post=post, user=user).first()
                old = vote.value if vote else 0
                if old == value:
                    return
                if vote and value == 0:
                    vote.delete()
                elif vote:
                    vote.value = value
                    vote.save(update_fields=['value'])
                else:
                    PostLike.objects.create(post=post, user=user, value=value)
                up = (value == PostLike.UP) - (old == PostLike.UP)
                down = (value == PostLike.DOWN) - (old == PostLike.DOWN)
                Post.objects.filter(pk=post.pk).update(
                    like_count=Greatest(F('like_count') + up, 0),
                    downvote_count=Greatest(F('downvote_count') + down, 0),
                )
                return
        except IntegrityError:
            continue


def vote_payload(post, user):
    post.refresh_from_db(fields=['like_count', 'downvote_count'])
    my_vote = PostLike.objects.filter(post=post, user=user).values_list('value', flat=True).first() or 0
    return {
        'my_vote': my_vote,
        'score': post.score,
        'like_count': post.like_count,
        'downvote_count': post.downvote_count,
        'liked': my_vote == PostLike.UP,
    }


class PostVoteView(CommunityView):
    @swagger_auto_schema(tags=[TAG], operation_description="Body: {value: 1 (upvote) | -1 (downvote) | 0 (clear your vote)}")
    def post(self, request, pk):
        post = self.get_post(pk)
        try:
            value = int(request.data.get('value'))
        except (TypeError, ValueError):
            value = None
        if value not in (PostLike.UP, PostLike.DOWN, 0):
            return Response({'value': ['Use 1, -1 or 0.']}, status=status.HTTP_400_BAD_REQUEST)
        if post.status != Post.PUBLISHED:
            return Response({'error': 'This post is not published yet.'}, status=status.HTTP_400_BAD_REQUEST)
        set_vote(post, request.user, value)
        return Response(vote_payload(post, request.user))


class PostLikeView(CommunityView):
    """The original like endpoint, kept for older app versions: a like is an upvote."""

    @swagger_auto_schema(tags=[TAG], operation_description="Upvote a post (older apps). Prefer /vote/.")
    def post(self, request, pk):
        post = self.get_post(pk)
        set_vote(post, request.user, PostLike.UP)
        return Response(vote_payload(post, request.user))

    @swagger_auto_schema(tags=[TAG], operation_description="Remove your upvote (older apps). Prefer /vote/.")
    def delete(self, request, pk):
        post = self.get_post(pk)
        if PostLike.objects.filter(post=post, user=request.user, value=PostLike.UP).exists():
            set_vote(post, request.user, 0)
        return Response(vote_payload(post, request.user))


class PostCommentView(CommunityView):
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = 'community_comment'

    @swagger_auto_schema(tags=[TAG], request_body=CommentSerializer,
                         operation_description="Body: {text, parent (optional comment id to reply to)}")
    def post(self, request, pk):
        post = self.get_post(pk)
        if post.status != Post.PUBLISHED:
            return Response({'error': 'This post is not published yet.'}, status=status.HTTP_400_BAD_REQUEST)
        context = {**self.context(), 'post': post, 'blocked_ids': blocked_user_ids(request.user)}
        serializer = CommentSerializer(data=request.data, context=context)
        serializer.is_valid(raise_exception=True)
        parent = serializer.validated_data.get('parent')
        with transaction.atomic():
            comment = serializer.save(post=post, author=request.user, depth=parent.depth + 1 if parent else 0)
            Post.objects.filter(pk=post.pk).update(comment_count=F('comment_count') + 1)
        return Response(CommentSerializer(comment, context=context).data, status=status.HTTP_201_CREATED)


class CommentDeleteView(CommunityView):
    @swagger_auto_schema(tags=[TAG], operation_description=(
        "Delete your comment, or a comment on your post. A comment with replies stays as a [deleted] placeholder."
    ))
    def delete(self, request, pk):
        comment = get_object_or_404(PostComment.objects.select_related('post'), pk=pk, is_deleted=False)
        if request.user.id not in (comment.author_id, comment.post.author_id):
            return Response({'error': 'You can only delete your own comments.'}, status=status.HTTP_403_FORBIDDEN)
        with transaction.atomic():
            if comment.replies.exists():
                comment.is_deleted = True
                comment.text = ''
                comment.save(update_fields=['is_deleted', 'text'])
            else:
                comment.delete()
            Post.objects.filter(pk=comment.post_id, comment_count__gt=0).update(comment_count=F('comment_count') - 1)
        return Response(status=status.HTTP_204_NO_CONTENT)


def thread_comments(post, blocked_ids, limit=300):
    """The latest `limit` comments plus the comments they reply to, oldest first.

    Comments that are gone (deleted, hidden by the gym, or by a blocked member) are dropped,
    unless a visible reply sits under them; then they stay as a placeholder.
    """
    base = PostComment.objects.select_related('author__member_profile__social_profile', 'post')
    by_id = {c.id: c for c in base.filter(post=post).order_by('-id')[:limit]}
    missing = {c.parent_id for c in by_id.values() if c.parent_id and c.parent_id not in by_id}
    while missing:  # pull in older ancestors so no reply is orphaned
        found = list(base.filter(post=post, id__in=missing))
        by_id.update((c.id, c) for c in found)
        missing = {c.parent_id for c in found if c.parent_id and c.parent_id not in by_id}

    def gone(c):
        return c.is_deleted or c.is_hidden or c.author_id in blocked_ids

    keep = set()
    for c in by_id.values():
        if gone(c):
            continue
        node = c
        while node is not None and node.id not in keep:
            keep.add(node.id)
            node = by_id.get(node.parent_id)
    return [by_id[i] for i in sorted(keep)]


class PostReportView(CommunityView):
    @swagger_auto_schema(tags=[TAG], request_body=ReportSerializer,
                         operation_description="Report a post. After 3 reports it is hidden until a moderator reviews it.")
    def post(self, request, pk):
        post = self.get_post(pk)
        if post.author_id == request.user.id:
            return Response({'error': "You can't report your own post."}, status=status.HTTP_400_BAD_REQUEST)
        serializer = ReportSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            with transaction.atomic():
                serializer.save(post=post, reporter=request.user)
                Post.objects.filter(pk=post.pk).update(report_count=F('report_count') + 1)
                Post.objects.filter(
                    pk=post.pk, status=Post.PUBLISHED, report_count__gte=Post.AUTO_HIDE_REPORTS,
                ).update(status=Post.HIDDEN, hidden_reason='Hidden after several reports')
        except IntegrityError:
            pass  # already reported
        return Response({'message': "Thanks. The gym's team will review this post."})


class MyProfileView(CommunityView):
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def payload(self, profile):
        count = Post.objects.filter(author=self.request.user).count()
        return SocialProfileSerializer(profile, context={**self.context(), 'post_count': count}).data

    @swagger_auto_schema(tags=[TAG], operation_description="Your display name, bio and avatar")
    def get(self, request):
        return Response(self.payload(SocialProfile.for_member(request.member)))

    @swagger_auto_schema(tags=[TAG], request_body=SocialProfileUpdateSerializer,
                         operation_description="Change display name or bio; multipart `avatar` file or remove_avatar=true")
    def patch(self, request):
        profile = SocialProfile.for_member(request.member)
        serializer = SocialProfileUpdateSerializer(profile, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        remove = serializer.validated_data.pop('remove_avatar', False)
        upload = request.FILES.get('avatar')
        content = compress_photo(upload) if upload else None
        serializer.save()
        if (remove or content) and profile.avatar:
            profile.avatar.delete(save=False)
            profile.avatar = None
        if content:
            profile.avatar.save(content.name, content, save=False)
        profile.save()
        return Response(self.payload(profile))


def _profile_user(profile):
    member = profile.member
    return member.user if member.user_id else None


class ProfileView(CommunityView):
    @swagger_auto_schema(tags=[TAG], operation_description="Another member's profile and the posts you may see (?before= for more)")
    def get(self, request, pk):
        profile = get_object_or_404(SocialProfile.objects.select_related('member__user'), pk=pk)
        user = _profile_user(profile)
        if user is None or UserBlock.objects.filter(blocker=user, blocked=request.user).exists():
            return Response({'error': 'Profile not found.'}, status=status.HTTP_404_NOT_FOUND)
        i_blocked = UserBlock.objects.filter(blocker=request.user, blocked=user).exists()
        posts_qs = visible_posts(request.member, request.app_settings).filter(author=user)
        # Members of other gyms are only visible through their public posts (or so you can unblock them).
        if profile.member.gym_id != request.member.gym_id and not i_blocked and not posts_qs.exists():
            return Response({'error': 'Profile not found.'}, status=status.HTTP_404_NOT_FOUND)
        posts, next_before = page(posts_qs, request.query_params.get('before'))
        data = SocialProfileSerializer(profile, context={**self.context(), 'post_count': posts_qs.count()}).data
        data['is_me'] = user.id == request.user.id
        data['blocked'] = i_blocked
        data['posts'] = PostSerializer(posts, many=True, context=self.context()).data
        data['next_before'] = next_before
        return Response(data)


class BlockView(CommunityView):
    @swagger_auto_schema(tags=[TAG], operation_description="Block a member: you stop seeing each other's posts and comments")
    def post(self, request, pk):
        profile = get_object_or_404(SocialProfile.objects.select_related('member__user'), pk=pk)
        user = _profile_user(profile)
        if user is None or user.id == request.user.id:
            return Response({'error': "You can't block this member."}, status=status.HTTP_400_BAD_REQUEST)
        UserBlock.objects.get_or_create(blocker=request.user, blocked=user)
        return Response({'blocked': True})

    @swagger_auto_schema(tags=[TAG], operation_description="Unblock a member")
    def delete(self, request, pk):
        profile = get_object_or_404(SocialProfile.objects.select_related('member__user'), pk=pk)
        UserBlock.objects.filter(blocker=request.user, blocked=_profile_user(profile)).delete()
        return Response({'blocked': False})
