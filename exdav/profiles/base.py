"""CalDAV server compatibility profile interface."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class ServerProfile:
    """Behavioural description of one CalDAV server family."""

    #: Value of ``caldav.type``.
    name: str

    #: python-caldav compatibility hint set to configure ``DAVClient``.
    caldav_features: str

    #: Extra headers sent with every PUT.
    put_headers: dict[str, str] = field(default_factory=dict)

    #: Extra headers sent with every DELETE.
    delete_headers: dict[str, str] = field(default_factory=dict)

    #: Whether the server honours ``If-None-Match: *`` to make a create fail
    #: rather than silently overwrite. This protocol trait is exposed
    #: separately from the safety capability above for diagnostics.
    honours_if_none_match: bool = False

    #: Whether the server honours ``If-Match`` on DELETE.
    honours_conditional_delete: bool = False

    #: Emit ``X-SOGo-Send-Appointment-Notifications`` as defence in depth. The
    #: primary protection against notifications is always the absence of
    #: organizer and attendee data.
    emit_sogo_notification_marker: bool = False

    #: Server-family path rooted below the deployment prefix. Both the
    #: configured URL and every discovered target must share this root; a
    #: mismatch is fatal because the profile controls mutation semantics.
    expected_url_hint: str | None = None

    def describe(self) -> str:
        return (
            f"{self.name} (features={self.caldav_features}, "
            f"conditional-delete={'yes' if self.honours_conditional_delete else 'no'}, "
            f"if-none-match={'yes' if self.honours_if_none_match else 'no'})"
        )
