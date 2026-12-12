"""
Flyby AI — CalTime-style timecards for the company profile (/me/timecard).

One timecard per employee per program week (1–30). Like a CalTime timecard,
each of the week's seven days has clock-in and clock-out times (up to four
shifts a day, e.g. before and after lunch), and the card adds up the shift,
daily and week totals. Days are real dates once the employee's start date is
set (Week 1 starts that day); without it they're Day 1–7.

Status:
    draft     saved by the employee, not sent (only they see it)
    pending   submitted for approval: locked; they can withdraw it to edit
    approved  an admin approved it, so the week's total is certified (intern_hours)
    declined  an admin declined it, with a reason emailed to them

A week has at most one open (draft or pending) timecard. Approved and declined
ones stay on record; changing an approved week starts a new timecard (a
correction) whose total replaces the certified hours once it's approved.
"""

import json
import re
from datetime import timedelta

from __init__ import db
from model.base import iso, new_uuid, utcnow

DAYS_PER_WEEK = 7
MAX_SHIFTS = 4
MAX_NOTE = 500
_TIME = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


class TimecardError(ValueError):
    """Something on the timecard to fix, worded for the employee."""


def week_dates(start_date, week):
    """The seven dates of program week ``week`` (Week 1 starts on the start date), or None."""
    if not start_date:
        return None
    first = start_date + timedelta(days=DAYS_PER_WEEK * (week - 1))
    return [first + timedelta(days=offset) for offset in range(DAYS_PER_WEEK)]


def week_for(start_date, day, max_week):
    """The program week ``day`` falls in (1..max_week), or None before the start date."""
    if not start_date or day < start_date:
        return None
    return min((day - start_date).days // DAYS_PER_WEEK + 1, max_week)


def day_label(dates, index):
    if dates:
        return f"{dates[index]:%a}, {dates[index]:%b} {dates[index].day}"
    return f"Day {index + 1}"


def _minutes(value):
    hours, minutes = value.split(":")
    return int(hours) * 60 + int(minutes)


def minutes_to_centihours(minutes):
    """Minutes worked → hundredths of an hour, rounded to the nearest (20 min → 33)."""
    return (int(minutes) * 100 + 30) // 60


def hours_text(minutes):
    """Minutes as decimal hours the way CalTime shows them: 450 → '7.50'."""
    return f"{minutes_to_centihours(minutes) / 100:.2f}"


def parse_entries(raw, dates=None, today=None):
    """
    Clean the shifts sent from the timecard, ``{day: [[in, out], ...]}`` with
    day 0–6 and times like "09:00". Returns (entries, total minutes) or raises
    TimecardError saying what to fix. Blank shifts are dropped.
    """
    if not isinstance(raw, dict):
        raise TimecardError("The timecard couldn't be read. Reload the page and try again.")
    entries, total = {}, 0
    for key, shifts in raw.items():
        try:
            day = int(key)
        except (TypeError, ValueError):
            raise TimecardError("The timecard couldn't be read. Reload the page and try again.")
        if not 0 <= day < DAYS_PER_WEEK or not isinstance(shifts, list):
            raise TimecardError("The timecard couldn't be read. Reload the page and try again.")
        label = day_label(dates, day)
        cleaned = []
        for shift in shifts:
            if not isinstance(shift, (list, tuple)) or len(shift) != 2:
                raise TimecardError("The timecard couldn't be read. Reload the page and try again.")
            start, end = (str(value or "").strip() for value in shift)
            if not start and not end:
                continue
            if not start or not end:
                raise TimecardError(f"{label}: enter both the In and the Out time.")
            if not _TIME.match(start) or not _TIME.match(end):
                raise TimecardError(f"{label}: enter times like 09:00 and 17:30.")
            if _minutes(end) <= _minutes(start):
                raise TimecardError(f"{label}: Out ({end}) has to be after In ({start}). "
                                    "Split a shift that runs past midnight into two days.")
            cleaned.append([start, end])
        if not cleaned:
            continue
        if len(cleaned) > MAX_SHIFTS:
            raise TimecardError(f"{label}: at most {MAX_SHIFTS} shifts a day.")
        cleaned.sort(key=lambda shift: _minutes(shift[0]))
        for before, after in zip(cleaned, cleaned[1:]):
            if _minutes(after[0]) < _minutes(before[1]):
                raise TimecardError(f"{label}: {before[0]}–{before[1]} and {after[0]}–{after[1]} overlap.")
        if dates and today and dates[day] > today:
            raise TimecardError(f"{label} hasn't happened yet. Log hours on or after the day you work them.")
        entries[str(day)] = cleaned
        total += sum(_minutes(end) - _minutes(start) for start, end in cleaned)
    return entries, total


class Timecard(db.Model):
    __tablename__ = 'timecards'

    DRAFT, PENDING, APPROVED, DECLINED = "draft", "pending", "approved", "declined"
    OPEN = (DRAFT, PENDING)

    id = db.Column(db.String(36), primary_key=True, default=new_uuid)
    _intern_id = db.Column(db.String(36), nullable=False, index=True)
    _week = db.Column(db.Integer, nullable=False)
    _status = db.Column(db.String(16), nullable=False, default=DRAFT, index=True)
    _entries = db.Column(db.Text, nullable=False, default="{}")     # {"0": [["09:00","12:00"], ...], ...}
    _minutes = db.Column(db.Integer, nullable=False, default=0)
    _centihours = db.Column(db.Integer, nullable=False, default=0)  # the week total, as certified
    _note = db.Column(db.String(MAX_NOTE), nullable=True)
    _created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    _updated_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    _submitted_at = db.Column(db.DateTime, nullable=True)
    _reviewed_by = db.Column(db.String(36), nullable=True)
    _reviewed_at = db.Column(db.DateTime, nullable=True)
    _decline_reason = db.Column(db.String(MAX_NOTE), nullable=True)
    # The email telling the approver it's waiting.
    _notified_at = db.Column(db.DateTime, nullable=True)
    _notify_error = db.Column(db.String(255), nullable=True)

    @property
    def entries(self):
        try:
            value = json.loads(self._entries or "{}")
        except ValueError:
            value = {}
        return value if isinstance(value, dict) else {}

    def set_entries(self, entries, minutes):
        self._entries = json.dumps(entries, sort_keys=True)
        self._minutes = minutes
        self._centihours = minutes_to_centihours(minutes)

    @property
    def hours(self):
        return hours_text(self._minutes)

    def days(self, dates=None):
        """The seven days with their shifts and totals, for showing the card."""
        entries, running, rows = self.entries, 0, []
        for index in range(DAYS_PER_WEEK):
            shifts = entries.get(str(index)) or []
            minutes = sum(_minutes(end) - _minutes(start) for start, end in shifts)
            running += minutes
            rows.append({"index": index, "label": day_label(dates, index),
                         "date": dates[index].isoformat() if dates else None, "shifts": shifts,
                         "minutes": minutes, "hours": hours_text(minutes), "period": hours_text(running)})
        return rows

    def read(self):
        return {
            "id": self.id,
            "week": self._week,
            "status": self._status,
            "entries": self.entries,
            "minutes": self._minutes,
            "hours": self.hours,
            "centihours": self._centihours,
            "note": self._note,
            "submittedAt": iso(self._submitted_at),
            "reviewedAt": iso(self._reviewed_at),
            "declineReason": self._decline_reason,
        }

    @staticmethod
    def open_for(intern_id, week):
        return (Timecard.query.filter(Timecard._intern_id == intern_id, Timecard._week == week,
                                      Timecard._status.in_(Timecard.OPEN))
                .order_by(Timecard._updated_at.desc()).first())

    @staticmethod
    def last_reviewed(intern_id, week):
        return (Timecard.query.filter(Timecard._intern_id == intern_id, Timecard._week == week,
                                      Timecard._status.in_((Timecard.APPROVED, Timecard.DECLINED)))
                .order_by(Timecard._reviewed_at.desc()).first())
