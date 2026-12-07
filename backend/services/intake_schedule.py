from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field, model_validator

CHICAGO = ZoneInfo("America/Chicago")
DURATION = timedelta(minutes=90)
BUFFER = timedelta(minutes=30)
DAILY_CAP = 3
HORIZON = 30


class Window(BaseModel):
    weekday: int = Field(ge=0, le=6)
    start: str = Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    end: str = Field(pattern=r"^(?:(?:[01][0-9]|2[0-3]):[0-5][0-9]|24:00)$")

    @model_validator(mode="after")
    def ordered(self):
        if self.start >= self.end:
            raise ValueError("Window end must be after start")
        return self


class Schedule(BaseModel):
    windows: list[Window] = Field(max_length=35)
    blocked_dates: list[date] = Field(default_factory=list, max_length=365)

    @model_validator(mode="after")
    def distinct(self):
        windows = sorted(self.windows, key=lambda w: (w.weekday, w.start))
        if any(a.weekday == b.weekday and a.end > b.start for a, b in zip(windows, windows[1:])):
            raise ValueError("Weekly windows cannot overlap")
        return self


DEFAULT = Schedule(windows=[Window(weekday=i, start="09:00", end="17:00") for i in range(6)])


def _boundary(day, hour, *, fold=0):
    if hour == "24:00":
        day, hour = day + timedelta(days=1), "00:00"
    wall = datetime.combine(day, time.fromisoformat(hour))
    while True:
        utc = wall.replace(tzinfo=CHICAGO, fold=fold).astimezone(timezone.utc)
        if utc.astimezone(CHICAGO).replace(tzinfo=None) == wall:
            return utc
        wall += timedelta(minutes=1)


def available_slots(schedule, now, bookings, busy=()):
    """Generate UTC starts from Chicago wall-clock windows; visit length is elapsed time."""
    first = now.astimezone(CHICAGO).date()
    blocked = set(schedule.blocked_dates)
    bookings = [start.astimezone(timezone.utc) for start in bookings]
    conflicts = [(start, start + DURATION) for start in bookings] + list(busy)
    slots = set()
    for offset in range(HORIZON):
        day = first + timedelta(days=offset)
        if day in blocked or sum(start.astimezone(CHICAGO).date() == day for start in bookings) >= DAILY_CAP:
            continue
        for window in sorted(schedule.windows, key=lambda w: w.start):
            if window.weekday != day.weekday():
                continue
            start = _boundary(day, window.start)
            close = _boundary(day, window.end, fold=1)
            while start + DURATION <= close:
                if start > now and not any(
                    start < end + BUFFER and start + DURATION + BUFFER > begin
                    for begin, end in conflicts
                ):
                    slots.add(start)
                start += DURATION + BUFFER
    return sorted(slots)


def slot_view(start):
    if not start:
        return None
    return {
        "start": start.isoformat(),
        "end": (start + DURATION).isoformat(),
        "label": start.astimezone(CHICAGO).strftime("%a, %b %-d at %-I:%M %p %Z"),
    }
