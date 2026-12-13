"""The slot engine: which start times a meeting type offers between two instants.

A slot is offered when all of these hold:

1. it falls inside the type's hours for that date (a date override, else the weekly hours),
   read as wall-clock time in the type's timezone;
2. it starts at least ``min_notice_minutes`` from now and within ``max_days_ahead`` days;
3. the slot, widened by the type's own buffers, overlaps no busy range: no event on the
   checked Google calendars and no other confirmed booking (of any type, widened by that
   booking's buffers), because the owner is one person;
4. the type's ``daily_limit`` for that date is not yet reached;
5. with ``daily_slot_picks`` set, it is one of that many slots picked from the day's free ones
   (with ``daily_slot_picks_max`` above it, the day's number is itself random in that range).

The picks are decided on the server and are the same for every visitor: each slot gets a fixed
hash-based rank and the day offers its best-ranked free slots, with no pattern in where they
fall. A picked slot changes only when it stops being free.
"""

from __future__ import annotations

import hashlib
from functools import lru_cache
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone as dt_timezone

from django.utils import timezone

from .models import Booking, EventType

UTC = dt_timezone.utc


@dataclass(frozen=True)
class Slot:
    start: datetime
    end: datetime


def _windows_for(event_type: EventType, day: date, weekly: dict, overrides: dict) -> list[tuple[time, time]]:
    rows = overrides.get(day)
    if rows:
        if any(row.is_unavailable for row in rows):
            return []
        return [(row.start_time, row.end_time) for row in rows]
    return weekly.get(day.weekday(), [])


def _local(day: date, moment: time, tz) -> datetime:
    """A wall-clock time on a date in a timezone, as an aware UTC instant (DST gaps resolve forward)."""
    return datetime.combine(day, moment, tzinfo=tz).astimezone(UTC)


def _overlaps(start: datetime, end: datetime, busy: list[tuple[datetime, datetime]]) -> bool:
    return any(start < b_end and b_start < end for b_start, b_end in busy)


def local_busy(range_start: datetime, range_end: datetime, exclude_uid=None) -> list[tuple[datetime, datetime]]:
    """Confirmed bookings and pending requests of every type near the range, each widened by its own buffers."""
    margin = timedelta(days=1)
    qs = (Booking.objects.filter(status__in=Booking.HOLDING,
                                 start_at__lt=range_end + margin, end_at__gt=range_start - margin)
          .select_related("event_type"))
    if exclude_uid:
        qs = qs.exclude(uid=exclude_uid)
    return [booking.busy_range() for booking in qs]


def _rank(event_type: EventType, slot: Slot) -> str:
    return hashlib.sha256(f"{event_type.pk}|{slot.start.isoformat()}".encode()).hexdigest()


COUNT_EPOCH = date(2026, 1, 1)


@lru_cache(maxsize=4096)
def _day_count(type_pk: int, low: int, high: int, day: date) -> int:
    """How many slots a day offers: random in [low, high], the same for everyone, and never the day before's number.

    Walked forward from a fixed epoch, each day choosing by hash among the numbers the previous day did not use."""
    choices = list(range(low, high + 1))
    count = None
    current = min(day, COUNT_EPOCH)
    while current <= day:
        options = [n for n in choices if n != count] or choices
        digest = hashlib.sha256(f"{type_pk}|count|{current.isoformat()}".encode()).digest()
        count = options[int.from_bytes(digest[:8], "big") % len(options)]
        current += timedelta(days=1)
    return count


def daily_count(event_type: EventType, day: date) -> int:
    low, high = event_type.daily_slot_picks, event_type.daily_slot_picks_max
    if not low or high <= low:
        return low
    return _day_count(event_type.pk, low, high, day)


def _pick(event_type: EventType, slots: list[Slot], day: date) -> list[Slot]:
    """The day's best-ranked free slots, as many as ``daily_count`` says, in time order."""
    count = daily_count(event_type, day)
    if not count or len(slots) <= count:
        return slots
    chosen = sorted(slots, key=lambda slot: _rank(event_type, slot))[:count]
    return sorted(chosen, key=lambda slot: slot.start)


def compute_slots(event_type: EventType, range_start: datetime, range_end: datetime,
                  busy: list[tuple[datetime, datetime]], now: datetime | None = None) -> list[Slot]:
    """Every offered slot whose start lies in [range_start, range_end). ``busy`` is all blocked time.

    Pure apart from the reads of the type's own rows and its day counts, so it can be tested
    with any busy list.
    """
    now = now or timezone.now()
    tz = event_type.tz
    duration = timedelta(minutes=event_type.duration_minutes)
    step = timedelta(minutes=max(event_type.slot_step_minutes, 1))
    before = timedelta(minutes=event_type.buffer_before_minutes)
    after = timedelta(minutes=event_type.buffer_after_minutes)
    # Picks are made per whole day, so the day is computed in full and cut to the range at the end.
    earliest = now + timedelta(minutes=event_type.min_notice_minutes)
    latest = now + timedelta(days=event_type.max_days_ahead)
    if max(range_start, earliest) >= min(range_end, latest):
        return []

    weekly: dict[int, list[tuple[time, time]]] = {}
    for window in event_type.windows.all():
        weekly.setdefault(window.weekday, []).append((window.start_time, window.end_time))
    first_day = max(range_start, earliest).astimezone(tz).date() - timedelta(days=1)
    last_day = min(range_end, latest).astimezone(tz).date() + timedelta(days=1)
    overrides: dict[date, list] = {}
    for row in event_type.overrides.filter(date__gte=first_day, date__lte=last_day):
        overrides.setdefault(row.date, []).append(row)

    per_day: dict[date, int] = {}
    if event_type.daily_limit:
        for booking in Booking.objects.filter(event_type=event_type, status__in=Booking.HOLDING,
                                              start_at__gte=_local(first_day, time(0), tz),
                                              start_at__lt=_local(last_day + timedelta(days=1), time(0), tz)):
            key = booking.start_at.astimezone(tz).date()
            per_day[key] = per_day.get(key, 0) + 1

    slots: list[Slot] = []
    day = first_day
    while day <= last_day:
        if event_type.daily_limit and per_day.get(day, 0) >= event_type.daily_limit:
            day += timedelta(days=1)
            continue
        day_slots: list[Slot] = []
        for start_t, end_t in sorted(_windows_for(event_type, day, weekly, overrides)):
            cursor = _local(day, start_t, tz)
            window_end = _local(day, end_t, tz)
            while cursor + duration <= window_end:
                if earliest <= cursor < latest and not _overlaps(cursor - before, cursor + duration + after, busy):
                    day_slots.append(Slot(cursor, cursor + duration))
                cursor += step
        slots += _pick(event_type, sorted(set(day_slots), key=lambda slot: slot.start), day)
        day += timedelta(days=1)
    slots = [slot for slot in slots if range_start <= slot.start < range_end]
    return sorted(set(slots), key=lambda slot: slot.start)


def available_slots(event_type: EventType, range_start: datetime, range_end: datetime,
                    fresh: bool = False, exclude_uid=None) -> list[Slot]:
    """Offered slots in a range, with Google busy time and local bookings both applied.

    ``fresh`` skips the free/busy cache: the reservation itself always checks against Google's
    current answer, so two visitors cannot book the same hour from a cached page.
    """
    from . import google

    busy = local_busy(range_start, range_end, exclude_uid=exclude_uid)
    busy += google.busy_ranges(range_start - timedelta(days=1), range_end + timedelta(days=1), fresh=fresh)
    return compute_slots(event_type, range_start, range_end, busy)


def is_available(event_type: EventType, start: datetime) -> bool:
    """Whether one exact start time is offered right now (Google checked fresh)."""
    day_start = start - timedelta(hours=1)
    day_end = start + timedelta(hours=1)
    return any(slot.start == start for slot in available_slots(event_type, day_start, day_end, fresh=True))
