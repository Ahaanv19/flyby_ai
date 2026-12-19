"""
Flyby AI — the company profile's HR features (UCPath-style), all in NEW tables.

Nothing here alters ``interns``, ``sso_accounts``, ``timecards`` or
``intern_hours``: every table below is made by ``db.create_all()`` on startup
and only ever points at an employee by their ``interns.id``.

``employee_details``: one row per employee, made the first time they save it:
preferred name, pronouns, phone, mailing address and emergency contact (they
edit these), plus their mentor (an admin sets that).

``time_off``: requests for days off (first and last day, type, note). Pending
until an admin approves or denies it; the employee can cancel one.

``learning_goals``: what an employee is working toward, set by an admin, each
with a status (not started, in progress, met).

``evaluations``: midpoint, final and check-in evaluations an admin writes.
Drafts stay with the admins; a shared one shows on the employee's profile.

``help_requests``: questions an employee asks from their profile, and the answer.

``announcements`` / ``announcement_reads``: notices to everyone on the
Employees list, and who's read each.

``policies`` / ``policy_acks``: (the Policies tab was removed 2026-12-18, since
the signed onboarding letter covers it; the tables and rows are kept.) Company policies and who accepted which
version. Editing a policy's text makes a new version that everyone accepts again.
A policy is for everyone on the list, or for interns only (every row that
isn't an admin's), so cofounders aren't asked to accept internship terms. A
policy can also count as accepted for anyone whose signed onboarding letter is
on file (it restates the letter), so they don't have to accept it again.

``weekly_reflections`` / ``reflection_replies``: three short answers an
employee can add with a week's timecard (what they worked on, what they
learned, what's blocking them), and admins' replies to them.

``first_week_plans``: a day-by-day plan for someone's first week, written by
an admin and shown on their profile with a countdown until they start.

``clock_punches``: someone who clocked in from the timecard and hasn't clocked
out yet (one row each). Clocking out turns it into a shift on that week's
timecard draft, as if they'd typed it.

``mentor_notes``: a shared log of 1:1 meetings (date, notes, next steps) that
the employee, their mentor and admins can all read and add to.

``portal_reminders``: every reminder email the scheduler sent (Friday
timecard, Monday digest, photo before the start date), claimed here first so
none goes out twice.
"""

import json

from sqlalchemy import inspect, text as sql_text

from __init__ import db
from model.base import iso, new_uuid, utcnow

TIME_OFF_KINDS = ("Vacation", "Sick", "School", "Personal", "Other")
GOAL_STATUSES = {"not_started": "Not started", "in_progress": "In progress", "met": "Met"}
EVALUATION_KINDS = {"midpoint": "Midpoint evaluation", "final": "Final evaluation", "check_in": "Check-in"}
EVALUATION_AREAS = (("quality", "Quality of work"), ("communication", "Communication"), ("initiative", "Initiative"),
                    ("reliability", "Reliability"), ("learning", "Learning and growth"))
RATING_LABELS = {1: "Needs improvement", 2: "Developing", 3: "Meets expectations", 4: "Exceeds expectations",
                 5: "Outstanding"}
HELP_TOPICS = ("Hours and timecard", "Time off", "Documents and letters", "Portal and sign-in", "Other")
NO_MENTOR = "none"          # employee_details._mentor_id when an admin chose "No mentor"
POLICY_AUDIENCES = {"everyone": "Everyone", "interns": "Interns only"}   # interns = every row that isn't an admin's
REFLECTION_FIELDS = (("workedOn", "_worked_on", "What I worked on"), ("learned", "_learned", "What I learned"),
                     ("blockers", "_blockers", "What's blocking me"))
REFLECTION_MAX = 1000
FIRST_WEEK_DAYS = 7
FIRST_WEEK_MAX = 600       # per day
MENTOR_NOTE_MAX = 2000


class EmployeeDetails(db.Model):
    """Contact and emergency information an employee keeps up to date, and their mentor."""
    __tablename__ = 'employee_details'

    _intern_id = db.Column(db.String(36), primary_key=True)
    _preferred_name = db.Column(db.String(80), nullable=True)
    _pronouns = db.Column(db.String(40), nullable=True)
    _phone = db.Column(db.String(40), nullable=True)
    _address = db.Column(db.String(300), nullable=True)
    _emergency_name = db.Column(db.String(120), nullable=True)
    _emergency_relationship = db.Column(db.String(60), nullable=True)
    _emergency_phone = db.Column(db.String(40), nullable=True)
    _emergency_email = db.Column(db.String(255), nullable=True)
    # An admin's choice: an admin's interns.id, NO_MENTOR, or empty for the default mentor.
    _mentor_id = db.Column(db.String(36), nullable=True)
    _updated_at = db.Column(db.DateTime, nullable=True)

    @staticmethod
    def of(intern_id):
        return db.session.get(EmployeeDetails, intern_id) if intern_id else None

    @staticmethod
    def get_or_new(intern_id):
        row = EmployeeDetails.of(intern_id)
        if row is None:
            row = EmployeeDetails(_intern_id=intern_id)
            db.session.add(row)
        return row

    @property
    def has_contact(self):
        return bool((self._phone or "").strip() and (self._address or "").strip())

    @property
    def has_emergency(self):
        return bool((self._emergency_name or "").strip() and (self._emergency_phone or "").strip())

    def read(self):
        return {
            "preferredName": self._preferred_name or "", "pronouns": self._pronouns or "", "phone": self._phone or "",
            "address": self._address or "", "emergencyName": self._emergency_name or "",
            "emergencyRelationship": self._emergency_relationship or "", "emergencyPhone": self._emergency_phone or "",
            "emergencyEmail": self._emergency_email or "", "updatedAt": iso(self._updated_at),
        }


class TimeOff(db.Model):
    """A request for one or more days off."""
    __tablename__ = 'time_off'
    PENDING, APPROVED, DENIED, CANCELLED = "pending", "approved", "denied", "cancelled"

    id = db.Column(db.String(36), primary_key=True, default=new_uuid)
    _intern_id = db.Column(db.String(36), nullable=False, index=True)
    _first_day = db.Column(db.Date, nullable=False)
    _last_day = db.Column(db.Date, nullable=False)
    _kind = db.Column(db.String(20), nullable=False, default="Personal")
    _note = db.Column(db.String(500), nullable=True)
    _status = db.Column(db.String(12), nullable=False, default=PENDING)
    _created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    _decided_by = db.Column(db.String(36), nullable=True)
    _decided_by_name = db.Column(db.String(120), nullable=True)
    _decided_at = db.Column(db.DateTime, nullable=True)
    _decision_note = db.Column(db.String(500), nullable=True)
    _notify_error = db.Column(db.String(255), nullable=True)

    @property
    def days(self):
        return (self._last_day - self._first_day).days + 1

    def covers(self, day):
        return self._first_day <= day <= self._last_day


class LearningGoal(db.Model):
    """Something an employee is working toward, set by an admin."""
    __tablename__ = 'learning_goals'

    id = db.Column(db.String(36), primary_key=True, default=new_uuid)
    _intern_id = db.Column(db.String(36), nullable=False, index=True)
    _title = db.Column(db.String(160), nullable=False)
    _detail = db.Column(db.String(1000), nullable=True)
    _status = db.Column(db.String(12), nullable=False, default="not_started")
    _created_by = db.Column(db.String(36), nullable=True)
    _created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    _updated_at = db.Column(db.DateTime, default=utcnow, nullable=False)

    def read(self):
        return {"id": self.id, "title": self._title, "detail": self._detail or "", "status": self._status,
                "statusLabel": GOAL_STATUSES.get(self._status, self._status)}


class Evaluation(db.Model):
    """A written evaluation. Only shared ones are visible to the employee."""
    __tablename__ = 'evaluations'

    id = db.Column(db.String(36), primary_key=True, default=new_uuid)
    _intern_id = db.Column(db.String(36), nullable=False, index=True)
    _kind = db.Column(db.String(20), nullable=False, default="check_in")
    _period = db.Column(db.String(80), nullable=True)
    _ratings = db.Column(db.Text, nullable=True)            # JSON {area: 1-5}
    _strengths = db.Column(db.Text, nullable=True)
    _growth = db.Column(db.Text, nullable=True)
    _comments = db.Column(db.Text, nullable=True)
    _evaluator_name = db.Column(db.String(120), nullable=True)
    _created_by = db.Column(db.String(36), nullable=True)
    _created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    _updated_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    _shared_at = db.Column(db.DateTime, nullable=True)
    _email_error = db.Column(db.String(255), nullable=True)

    @property
    def ratings(self):
        try:
            data = json.loads(self._ratings or "{}")
        except ValueError:
            return {}
        return {key: int(value) for key, value in data.items()
                if key in dict(EVALUATION_AREAS) and str(value).isdigit() and 1 <= int(value) <= 5}

    @property
    def kind_label(self):
        return EVALUATION_KINDS.get(self._kind, "Evaluation")


class HelpRequest(db.Model):
    """A question an employee asked from their profile, and the answer."""
    __tablename__ = 'help_requests'
    OPEN, ANSWERED = "open", "answered"

    id = db.Column(db.String(36), primary_key=True, default=new_uuid)
    _intern_id = db.Column(db.String(36), nullable=False, index=True)
    _topic = db.Column(db.String(40), nullable=False, default="Other")
    _subject = db.Column(db.String(120), nullable=False)
    _message = db.Column(db.Text, nullable=False)
    _status = db.Column(db.String(12), nullable=False, default=OPEN)
    _created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    _notify_error = db.Column(db.String(255), nullable=True)
    _answer = db.Column(db.Text, nullable=True)
    _answered_by = db.Column(db.String(36), nullable=True)
    _answered_by_name = db.Column(db.String(120), nullable=True)
    _answered_at = db.Column(db.DateTime, nullable=True)
    _answer_email_error = db.Column(db.String(255), nullable=True)


class Announcement(db.Model):
    """A notice to everyone on the Employees list."""
    __tablename__ = 'announcements'

    id = db.Column(db.String(36), primary_key=True, default=new_uuid)
    _title = db.Column(db.String(120), nullable=False)
    _body = db.Column(db.Text, nullable=False)
    _created_by = db.Column(db.String(36), nullable=True)
    _author_name = db.Column(db.String(120), nullable=True)
    _created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    _emailed = db.Column(db.Integer, nullable=False, default=0)
    _email_failures = db.Column(db.Integer, nullable=False, default=0)


class AnnouncementRead(db.Model):
    __tablename__ = 'announcement_reads'
    __table_args__ = (db.UniqueConstraint('_announcement_id', '_intern_id', name='uq_announcement_read'),)

    id = db.Column(db.String(36), primary_key=True, default=new_uuid)
    _announcement_id = db.Column(db.String(36), nullable=False, index=True)
    _intern_id = db.Column(db.String(36), nullable=False, index=True)
    _read_at = db.Column(db.DateTime, default=utcnow, nullable=False)


class Policy(db.Model):
    """A company policy everyone on the Employees list reads and accepts."""
    __tablename__ = 'policies'

    id = db.Column(db.String(36), primary_key=True, default=new_uuid)
    _title = db.Column(db.String(160), nullable=False)
    _body = db.Column(db.Text, nullable=False)
    _version = db.Column(db.Integer, nullable=False, default=1)
    _active = db.Column(db.Boolean, nullable=False, default=True)
    _audience = db.Column(db.String(16), nullable=False, default="everyone", server_default="everyone")
    _letter_covers = db.Column(db.Boolean, nullable=False, default=False, server_default="0")
    _created_by = db.Column(db.String(36), nullable=True)
    _created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    _updated_at = db.Column(db.DateTime, default=utcnow, nullable=False)

    @property
    def audience(self):
        return self._audience if self._audience in POLICY_AUDIENCES else "everyone"

    @property
    def audience_label(self):
        return POLICY_AUDIENCES[self.audience]

    def applies_to(self, intern):
        """Is this policy for this person? Interns-only policies skip admins' rows."""
        return self.audience != "interns" or not intern.is_admin_row

    def covered_by_letter(self, intern):
        """Counts as accepted: this policy says a signed onboarding letter is enough, and theirs is on file."""
        return bool(self._letter_covers) and not intern.is_admin_row and bool(intern._letter_path)

    @staticmethod
    def active():
        return Policy.query.filter_by(_active=True).order_by(Policy._created_at).all()

    @staticmethod
    def active_for(intern):
        return [policy for policy in Policy.active() if policy.applies_to(intern)]


class PolicyAck(db.Model):
    """Someone accepted one version of a policy. Kept for every version (the record)."""
    __tablename__ = 'policy_acks'
    __table_args__ = (db.UniqueConstraint('_policy_id', '_intern_id', '_version', name='uq_policy_ack'),)

    id = db.Column(db.String(36), primary_key=True, default=new_uuid)
    _policy_id = db.Column(db.String(36), nullable=False, index=True)
    _intern_id = db.Column(db.String(36), nullable=False, index=True)
    _version = db.Column(db.Integer, nullable=False)
    _acked_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    _ip = db.Column(db.String(64), nullable=True)


class WeeklyReflection(db.Model):
    """What an employee worked on, learned and is blocked by in one program week (all optional)."""
    __tablename__ = 'weekly_reflections'
    __table_args__ = (db.UniqueConstraint('_intern_id', '_week', name='uq_weekly_reflection'),)

    id = db.Column(db.String(36), primary_key=True, default=new_uuid)
    _intern_id = db.Column(db.String(36), nullable=False, index=True)
    _week = db.Column(db.Integer, nullable=False)
    _worked_on = db.Column(db.Text, nullable=True)
    _learned = db.Column(db.Text, nullable=True)
    _blockers = db.Column(db.Text, nullable=True)
    _created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    _updated_at = db.Column(db.DateTime, default=utcnow, nullable=False)

    @property
    def is_empty(self):
        return not any((getattr(self, column) or "").strip() for _key, column, _label in REFLECTION_FIELDS)

    def read(self):
        return {key: getattr(self, column) or "" for key, column, _label in REFLECTION_FIELDS}

    @staticmethod
    def of(intern_id, week):
        return WeeklyReflection.query.filter_by(_intern_id=intern_id, _week=week).first()


class ReflectionReply(db.Model):
    """An admin's reply to a weekly reflection."""
    __tablename__ = 'reflection_replies'

    id = db.Column(db.String(36), primary_key=True, default=new_uuid)
    _reflection_id = db.Column(db.String(36), nullable=False, index=True)
    _author_id = db.Column(db.String(36), nullable=True)          # the admin's users.uuid
    _author_name = db.Column(db.String(120), nullable=True)
    _body = db.Column(db.Text, nullable=False)
    _created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    _email_error = db.Column(db.String(255), nullable=True)


class FirstWeekPlan(db.Model):
    """What someone does on each day of their first week, written by an admin."""
    __tablename__ = 'first_week_plans'

    _intern_id = db.Column(db.String(36), primary_key=True)
    _days = db.Column(db.Text, nullable=False, default="{}")     # {"0": "Laptop setup, meet the team", ...}
    _updated_by = db.Column(db.String(36), nullable=True)
    _updated_at = db.Column(db.DateTime, default=utcnow, nullable=False)

    @property
    def days(self):
        """[text or "", ...] for day 1 to FIRST_WEEK_DAYS."""
        try:
            data = json.loads(self._days or "{}")
        except ValueError:
            data = {}
        data = data if isinstance(data, dict) else {}
        return [str(data.get(str(index)) or "") for index in range(FIRST_WEEK_DAYS)]

    def set_days(self, texts):
        self._days = json.dumps({str(index): text for index, text in enumerate(texts) if text}, sort_keys=True)

    @property
    def has_any(self):
        return any(self.days)

    @staticmethod
    def of(intern_id):
        return db.session.get(FirstWeekPlan, intern_id) if intern_id else None


class ClockPunch(db.Model):
    """Someone clocked in from their timecard and hasn't clocked out yet."""
    __tablename__ = 'clock_punches'

    _intern_id = db.Column(db.String(36), primary_key=True)
    _day = db.Column(db.Date, nullable=False)                     # Flyby's local date when they clocked in
    _clock_in = db.Column(db.String(5), nullable=False)           # "09:02", local time
    _created_at = db.Column(db.DateTime, default=utcnow, nullable=False)


class MentorNote(db.Model):
    """One 1:1 meeting: when, what was talked about and what happens next."""
    __tablename__ = 'mentor_notes'
    EMPLOYEE, ADMIN = "employee", "admin"

    id = db.Column(db.String(36), primary_key=True, default=new_uuid)
    _intern_id = db.Column(db.String(36), nullable=False, index=True)
    _met_on = db.Column(db.Date, nullable=False)
    _notes = db.Column(db.Text, nullable=False)
    _next_steps = db.Column(db.Text, nullable=True)
    _author_kind = db.Column(db.String(12), nullable=False, default=ADMIN)
    _author_id = db.Column(db.String(36), nullable=True)          # interns.id for the employee, users.uuid for an admin
    _author_name = db.Column(db.String(120), nullable=True)
    _created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    _updated_at = db.Column(db.DateTime, default=utcnow, nullable=False)


class PortalReminder(db.Model):
    """A reminder email the scheduler sent (or found nothing to send for), claimed here before sending."""
    __tablename__ = 'portal_reminders'
    __table_args__ = (db.UniqueConstraint('_kind', '_key', name='uq_portal_reminder'),)

    id = db.Column(db.String(36), primary_key=True, default=new_uuid)
    _kind = db.Column(db.String(30), nullable=False)
    _key = db.Column(db.String(80), nullable=False)               # who and which week/day it was for
    _intern_id = db.Column(db.String(36), nullable=True, index=True)
    _created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    _sent_at = db.Column(db.DateTime, nullable=True)
    _result = db.Column(db.String(255), nullable=True)            # why nothing was sent, or the mail error


def accepted_versions(intern_id):
    """{policy id: highest version this person accepted}."""
    out = {}
    for ack in PolicyAck.query.filter_by(_intern_id=intern_id).all():
        out[ack._policy_id] = max(out.get(ack._policy_id, 0), ack._version)
    return out


def policies_due(intern):
    """Active policies for this person whose current version they haven't accepted (or that their signed
    onboarding letter doesn't already cover)."""
    accepted = accepted_versions(intern.id)
    return [policy for policy in Policy.active_for(intern)
            if accepted.get(policy.id, 0) < policy._version and not policy.covered_by_letter(intern)]


def unread_announcements(intern_id):
    read = {row._announcement_id for row in AnnouncementRead.query.filter_by(_intern_id=intern_id).all()}
    return [a for a in Announcement.query.order_by(Announcement._created_at.desc()).all() if a.id not in read]


def paragraphs(text):
    """Text split into paragraphs (blank lines) of lines, for templates to show safely."""
    blocks, current = [], []
    for line in (text or "").replace("\r\n", "\n").split("\n"):
        if line.strip():
            current.append(line.rstrip())
        elif current:
            blocks.append(current)
            current = []
    if current:
        blocks.append(current)
    return blocks


def text_blocks(text):
    """paragraphs(), with each run of lines that start with "- " shown as a bulleted list."""
    out = []
    for lines in paragraphs(text):
        run, bullets = [], False
        for line in lines:
            is_bullet = line.lstrip().startswith("- ")
            if run and is_bullet != bullets:
                out.append({"list": bullets, "lines": run})
                run = []
            bullets = is_bullet
            run.append(line.lstrip()[2:].strip() if is_bullet else line)
        if run:
            out.append({"list": bullets, "lines": run})
    return out


def ensurePeopleColumns():
    """Add columns these tables gained after they were first made (create_all never adds a column)."""
    added = {"policies": {"_audience": "VARCHAR(16) NOT NULL DEFAULT 'everyone'",
                          "_letter_covers": "BOOLEAN NOT NULL DEFAULT 0"}}
    inspector = inspect(db.engine)
    tables = set(inspector.get_table_names())
    for table, columns in added.items():
        if table not in tables:
            continue  # create_all builds it with every column
        existing = {column["name"] for column in inspector.get_columns(table)}
        for name, sql_type in columns.items():
            if name not in existing:
                with db.engine.begin() as connection:
                    connection.execute(sql_text(f"ALTER TABLE {table} ADD COLUMN {name} {sql_type}"))
                print(f"Added column {table}.{name}")
