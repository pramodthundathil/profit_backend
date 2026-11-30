"""Numbers for the trainer's coaching page: nutrition trends, workout adherence and what needs a reply."""
from datetime import timedelta

from django.db.models import Count, Sum

from foodlog.models import FoodLog
from training.models import TrainerInstruction, WorkoutLog

MACROS = ('calories', 'protein_g', 'carbs_g', 'fat_g')


def diet_targets(member):
    diet = TrainerInstruction.objects.filter(member=member, kind=TrainerInstruction.DIET, is_active=True).first()
    if not diet:
        return None
    return {key: diet.plan.get(key) for key in MACROS}


def daily_nutrition(member, start, end):
    """Totals per day from start to end, oldest first, with days that have no meals filled in as zero."""
    rows = (
        FoodLog.objects.filter(member=member, log_date__range=(start, end))
        .values('log_date')
        .annotate(meals=Count('id'), calories=Sum('calories'), protein_g=Sum('protein_g'),
                  carbs_g=Sum('carbs_g'), fat_g=Sum('fat_g'))
    )
    by_day = {row['log_date']: row for row in rows}
    days = []
    day = start
    while day <= end:
        row = by_day.get(day, {})
        days.append({
            'date': day,
            'meals': row.get('meals', 0),
            **{key: float(row.get(key) or 0) for key in MACROS},
        })
        day += timedelta(days=1)
    return days


def _best_plan_day(plan, completed):
    """The plan day the member's ticks fit best, as (name, done, total)."""
    completed = set(completed or [])
    best = None
    for day in plan.get('days', []):
        ids = {e.get('id') for e in day.get('exercises', [])}
        if not ids:
            continue
        done = len(ids & completed)
        if best is None or done > best[1] or (done == best[1] and len(ids) < best[2]):
            best = (day.get('name') or 'Workout', done, len(ids))
    return best


def workout_days(member, start, end):
    """One entry per day from start to end: how much of a workout day the member ticked off."""
    logs = WorkoutLog.objects.filter(
        instruction__member=member, log_date__range=(start, end),
    ).select_related('instruction')
    by_day = {}
    for log in logs:
        best = _best_plan_day(log.instruction.plan, log.completed)
        if not best or not best[1]:
            continue
        current = by_day.get(log.log_date)
        if current is None or best[1] / best[2] > current['ratio']:
            by_day[log.log_date] = {'name': best[0], 'done': best[1], 'total': best[2], 'ratio': best[1] / best[2]}

    days = []
    day = start
    while day <= end:
        entry = by_day.get(day)
        level = 0
        if entry:
            level = 4 if entry['ratio'] >= 1 else 3 if entry['ratio'] >= .66 else 2 if entry['ratio'] >= .33 else 1
        days.append({'date': day, 'entry': entry, 'level': level})
        day += timedelta(days=1)
    return days


def logging_streak(member, today):
    """Days in a row, ending today or yesterday, on which the member logged a meal or a workout."""
    since = today - timedelta(days=90)
    active = set(FoodLog.objects.filter(member=member, log_date__range=(since, today))
                 .values_list('log_date', flat=True))
    active |= {
        log.log_date for log in WorkoutLog.objects.filter(instruction__member=member, log_date__range=(since, today))
        if log.completed
    }
    day = today if today in active else today - timedelta(days=1)
    streak = 0
    while day in active:
        streak += 1
        day -= timedelta(days=1)
    return streak


def awaiting_reply(instructions):
    """Instructions whose latest message is from the member. Uses prefetched comments."""
    waiting = []
    for ins in instructions:
        comments = list(ins.comments.all())
        if comments and comments[-1].author and comments[-1].author.role == 'member':
            ins.last_comment = comments[-1]
            waiting.append(ins)
    return waiting


def _pct(value, target):
    if not target:
        return None
    return round(value / float(target) * 100)


def overview(member, end, instructions, today):
    """Everything the Overview tab shows, for the 7 days ending `end`."""
    targets = diet_targets(member)
    nutrition = daily_nutrition(member, end - timedelta(days=13), end)
    week = nutrition[-7:]
    logged = [d for d in week if d['meals']]

    averages = {key: (sum(d[key] for d in logged) / len(logged) if logged else 0) for key in MACROS}
    on_target_days = 0
    if targets and targets.get('calories'):
        on_target_days = sum(1 for d in logged if abs(d['calories'] - targets['calories']) <= targets['calories'] * .1)

    workouts = workout_days(member, end - timedelta(days=27), end)
    week_workouts = [d for d in workouts[-7:] if d['entry']]
    week_ratio = sum(d['entry']['ratio'] for d in week_workouts) / len(week_workouts) if week_workouts else 0
    active_workout = next((i for i in instructions if i.is_active and i.kind == TrainerInstruction.WORKOUT), None)
    planned_per_week = len(active_workout.plan.get('days', [])) if active_workout else 0

    pending = list(
        FoodLog.objects.filter(member=member, log_date__range=(end - timedelta(days=6), end), feedback__isnull=True)
        .order_by('-log_date', '-meal_time')[:6]
    )
    pending_count = FoodLog.objects.filter(
        member=member, log_date__range=(end - timedelta(days=6), end), feedback__isnull=True,
    ).count()

    return {
        'targets': targets,
        'days_logged': len(logged),
        'meals_week': sum(d['meals'] for d in week),
        'averages': averages,
        'avg_calorie_pct': _pct(averages['calories'], targets and targets.get('calories')),
        'avg_protein_pct': _pct(averages['protein_g'], targets and targets.get('protein_g')),
        'on_target_days': on_target_days,
        'workouts_week': len(week_workouts),
        'planned_per_week': planned_per_week,
        'workout_completion': round(week_ratio * 100),
        'workout_grid': workouts,
        'streak': logging_streak(member, today),
        'pending_meals': pending,
        'pending_count': pending_count,
        'chart': {
            'labels': [d['date'].strftime('%a %d') for d in nutrition],
            'calories': [round(d['calories']) for d in nutrition],
            'protein': [round(d['protein_g'], 1) for d in nutrition],
            'carbs': [round(d['carbs_g'], 1) for d in nutrition],
            'fat': [round(d['fat_g'], 1) for d in nutrition],
            'target': (targets or {}).get('calories'),
        },
    }


def instruction_adherence(instruction, end, days=14):
    """For a workout plan: per-day completion strip and how often each exercise was ticked."""
    start = max(end - timedelta(days=days - 1), instruction.start_date)
    logs = {log.log_date: log for log in instruction.workout_logs.filter(log_date__range=(start, end))}
    strip = []
    counts = {}
    day = end - timedelta(days=days - 1)
    while day <= end:
        log = logs.get(day)
        best = _best_plan_day(instruction.plan, log.completed) if log else None
        ratio = best[1] / best[2] if best and best[1] else 0
        strip.append({
            'date': day,
            'before_start': day < instruction.start_date,
            'level': 0 if not ratio else 4 if ratio >= 1 else 3 if ratio >= .66 else 2 if ratio >= .33 else 1,
            'label': f"{best[0]}: {best[1]}/{best[2]}" if best and best[1] else 'Nothing ticked',
        })
        for exercise_id in (log.completed if log else []):
            counts[exercise_id] = counts.get(exercise_id, 0) + 1
        day += timedelta(days=1)
    sessions = sum(1 for s in strip if s['level'])
    return {'strip': strip, 'sessions': sessions, 'counts': counts}
