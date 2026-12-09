"""
Flyby AI — interns, for the console's Interns page (``/interns``).

A row per intern: their name and email, their signed onboarding letter (a PDF
kept privately under ``instance/interns/<id>/``, never in git or a public
folder), and whether the welcome email went out. An intern can be added before
their letter comes back; uploading it later sends the welcome email and marks
them processed. New table only:
``db.create_all()`` makes it on startup and nothing existing is altered.
"""

from __init__ import db
from model.base import iso, new_uuid, utcnow


class Intern(db.Model):
    __tablename__ = 'interns'

    id = db.Column(db.String(36), primary_key=True, default=new_uuid)
    _name = db.Column(db.String(120), nullable=False)
    _email = db.Column(db.String(255), nullable=False, index=True)
    _letter_filename = db.Column(db.String(255), nullable=True)   # as uploaded, for downloads
    _letter_path = db.Column(db.String(255), nullable=True)       # relative to the instance folder
    _letter_size = db.Column(db.Integer, nullable=True)
    _uploaded_by = db.Column(db.String(36), nullable=True)
    _created_at = db.Column(db.DateTime, default=utcnow, nullable=False)
    _email_sent_at = db.Column(db.DateTime, nullable=True)
    _emails_sent = db.Column(db.Integer, default=0, nullable=False)
    _email_error = db.Column(db.String(255), nullable=True)

    def read(self):
        return {
            "id": self.id,
            "name": self._name,
            "email": self._email,
            "hasLetter": bool(self._letter_path),
            "letterFilename": self._letter_filename,
            "letterSize": self._letter_size,
            # Processed = signed letter on file and the welcome email went out.
            "processed": bool(self._letter_path and self._email_sent_at),
            "createdAt": iso(self._created_at),
            "emailSentAt": iso(self._email_sent_at),
            "emailsSent": self._emails_sent or 0,
            "emailError": self._email_error,
        }
