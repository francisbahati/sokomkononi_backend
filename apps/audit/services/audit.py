"""Helper used throughout the codebase to log admin actions."""
import ipaddress
import logging
import re

from django.conf import settings

from ..models import AuditLog

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Katalogi ya ujumbe wa lugha mbili (sw, en) kwa kila action.
#   log_action(request=request, action="listing.approved",
#              target=listing.title, params={"name": listing.title})
# details_sw na details_en ZOTE mbili zinajazwa kila wakati.
#
# Sehemu za hiari: [[ ... ]]  -> sehemu hiyo inaondolewa kabisa kama kuna
# placeholder yoyote ndani yake ambayo haikutolewa (None, "", 0, []).
# Mfano: '... limekataliwa.[[ Sababu: {reason}]]' haitaonyesha "Sababu: —".
# Placeholder ambazo si za hiari zikikosekana zinakuwa "—".
#
# Istilahi (zinafuata UI): Mali = listing, Deal, Trash, kumbukumbu = logs.
# ---------------------------------------------------------------------------
AUDIT_TEMPLATES = {
    # Listings
    "listing.approved":  ('Mali "{name}" imeidhinishwa.', 'Listing "{name}" was approved.'),
    "listing.rejected":  ('Mali "{name}" imekataliwa.[[ Sababu: {reason}]]', 'Listing "{name}" was rejected.[[ Reason: {reason}]]'),
    "listing.deleted":   ('Mali "{name}" imefutwa.', 'Listing "{name}" was deleted.'),
    "listing.restored":  ('Mali "{name}" imerejeshwa.', 'Listing "{name}" was restored.'),
    "listing.disapproved":       ('Idhini ya mali "{name}" imeondolewa.[[ Sababu: {reason}]]', 'Approval of listing "{name}" was revoked.[[ Reason: {reason}]]'),
    "listing.marked_sold":       ('Mali "{name}" imewekwa kama IMEUZWA.', 'Listing "{name}" was marked as SOLD.'),
    "listing.request_edit":      ('Marekebisho yameombwa kwa mali "{name}".[[ Sababu: {reason}]]', 'Edit requested for listing "{name}".[[ Reason: {reason}]]'),
    "listing.request_payment":   ('Malipo yameombwa kwa mali "{name}".', 'Payment requested for listing "{name}".'),
    "listing.finalize_approved": ('Idhini ya mwisho ya mali "{name}" imekamilika.', 'Listing "{name}" received final approval.'),
    "listing.bulk_approved":     ('Mali {count} zimeidhinishwa kwa pamoja.[[ IDs: {ids}]]', '{count} listings were bulk approved.[[ IDs: {ids}]]'),
    "listing.bulk_rejected":     ('Mali {count} zimekataliwa kwa pamoja.[[ IDs: {ids}]]', '{count} listings were bulk rejected.[[ IDs: {ids}]]'),
    "listing.bulk_deleted":      ('Mali {count} zimefutwa kwa pamoja.[[ IDs: {ids}]]', '{count} listings were bulk deleted.[[ IDs: {ids}]]'),

    # Users
    "user.suspended":  ('Mtumiaji "{name}" amesimamishwa.[[ Sababu: {reason}]]', 'User "{name}" was suspended.[[ Reason: {reason}]]'),
    "user.activated":  ('Mtumiaji "{name}" amewashwa.', 'User "{name}" was activated.'),
    "user.verified":   ('Mtumiaji "{name}" amethibitishwa.', 'User "{name}" was verified.'),
    "user.deleted":    ('Mtumiaji "{name}" amefutwa.', 'User "{name}" was deleted.'),
    "user.updated":    ('Mtumiaji "{name}" amebadilishwa.[[ Sehemu: {fields}]]', 'User "{name}" was updated.[[ Fields: {fields}]]'),
    "user.permanent_deleted": ('Mtumiaji "{name}" amefutwa kabisa.[[ Sababu: {reason}]]', 'User "{name}" was permanently deleted.[[ Reason: {reason}]]'),

    # Verifications
    "verification.approved": ('Uthibitisho wa "{name}" umeidhinishwa.', 'Verification for "{name}" was approved.'),
    "verification.rejected": ('Uthibitisho wa "{name}" umekataliwa.[[ Sababu: {reason}]]', 'Verification for "{name}" was rejected.[[ Reason: {reason}]]'),
    "verification.created": ('Ombi la uthibitisho "{type}" la "{subject}" limeundwa.', 'Verification request "{type}" for "{subject}" was created.'),
    "verification.documents_requested": ('Nyaraka zaidi zimeombwa kwa uthibitisho wa "{name}".[[ Ujumbe: {message}]]', 'More documents requested for verification "{name}".[[ Message: {message}]]'),
    "verification.document_uploaded": ('Nyaraka "{filename}" imepakiwa kwa ombi #{request_id}.', 'Document "{filename}" was uploaded for request #{request_id}.'),
    "verification.document_streamed": ('Nyaraka ya uthibitisho imefunguliwa.[[ Hifadhi: {storage}]]', 'Verification document was accessed.[[ Storage: {storage}]]'),
    "verification.deleted": ('Ombi la uthibitisho "{name}" limefutwa.', 'Verification request "{name}" was deleted.'),

    # Deals / disputes / refunds
    "dispute.resolved":        ('Mgogoro wa "{name}" umetatuliwa.', 'Dispute for "{name}" was resolved.'),
    "deal.cancelled":          ('Deal "{name}" imeghairiwa.', 'Deal "{name}" was cancelled.'),
    "deal.cancelled_by_admin": ('Deal "{name}" imeghairiwa na msimamizi.[[ Sababu: {reason}]]', 'Deal "{name}" was cancelled by an admin.[[ Reason: {reason}]]'),
    "deal.reported":           ('Deal "{name}" imeripotiwa.[[ Sababu: {reason}]]', 'Deal "{name}" was reported.[[ Reason: {reason}]]'),
    "refund.issued":           ('Marejesho yametolewa kwa "{name}".', 'Refund issued for "{name}".'),

    # Fees
    "fee.created": ('Ada "{name}" imeundwa.', 'Fee "{name}" was created.'),
    "fee.updated": ('Ada "{name}" imebadilishwa.', 'Fee "{name}" was updated.'),
    "fee.deleted": ('Ada "{name}" imefutwa.', 'Fee "{name}" was deleted.'),

    # Categories
    "category.created":   ('Kategoria "{name}" imeundwa.', 'Category "{name}" was created.'),
    "category.updated":   ('Kategoria "{name}" imebadilishwa.', 'Category "{name}" was updated.'),
    "category.deleted":   ('Kategoria "{name}" imefutwa.', 'Category "{name}" was deleted.'),
    "category.reordered": ('Mpangilio wa kategoria umebadilishwa.', 'Categories were reordered.'),

    # Announcements
    "announcement.created":  ('Tangazo la mfumo "{name}" limeundwa.', 'Announcement "{name}" was created.'),
    "announcement.updated":  ('Tangazo la mfumo "{name}" limebadilishwa.', 'Announcement "{name}" was updated.'),
    "announcement.sent":     ('Tangazo la mfumo "{name}" limetumwa.', 'Announcement "{name}" was sent.'),
    "announcement.sent_now": ('Tangazo la mfumo "{name}" limetumwa sasa hivi.', 'Announcement "{name}" was sent immediately.'),
    "announcement.deleted":  ('Tangazo la mfumo "{name}" limefutwa.', 'Announcement "{name}" was deleted.'),

    # Content banners
    "content.banner.created": ('Banner "{name}" imeundwa.', 'Banner "{name}" was created.'),
    "content.banner.updated": ('Banner "{name}" imebadilishwa.', 'Banner "{name}" was updated.'),
    "content.banner.deleted": ('Banner "{name}" imefutwa.', 'Banner "{name}" was deleted.'),

    # Bundles
    "bundle.created": ('Kifurushi "{name}" kimeundwa.', 'Bundle "{name}" was created.'),
    "bundle.updated": ('Kifurushi "{name}" kimebadilishwa.', 'Bundle "{name}" was updated.'),
    "bundle.deleted": ('Kifurushi "{name}" kimefutwa.', 'Bundle "{name}" was deleted.'),

    # RBAC
    "rbac.role.created":   ('Role "{name}" imeundwa.', 'Role "{name}" was created.'),
    "rbac.role.updated":   ('Role "{name}" imebadilishwa.', 'Role "{name}" was updated.'),
    "rbac.role.deleted":   ('Role "{name}" imefutwa.', 'Role "{name}" was deleted.'),
    "rbac.staff.assigned": ('Role "{role}" imepewa "{user}".', 'Role "{role}" was assigned to "{user}".'),
    "rbac.staff.removed":  ('Role "{role}" imeondolewa kwa "{user}".', 'Role "{role}" was removed from "{user}".'),

    # Tickets
    "ticket.created":              ('Tiketi {code} imeundwa[[: {name}]].', 'Ticket {code} was created[[: {name}]].'),
    "ticket.message_added":        ('Ujumbe umeongezwa kwenye tiketi {code} na {user}.[[ Viambatisho: {count}]]', 'Message added to ticket {code} by {user}.[[ Attachments: {count}]]'),
    "ticket.attachments_uploaded": ('Viambatisho {count} vimepakiwa kwenye tiketi {code}.', '{count} attachments were uploaded to ticket {code}.'),
    "ticket.status_changed":       ('Hali ya tiketi {code} imebadilishwa: {old} → {new}.', 'Status of ticket {code} changed: {old} → {new}.'),
    "ticket.priority_changed":     ('Kipaumbele cha tiketi {code} kimebadilishwa: {old} → {new}.', 'Priority of ticket {code} changed: {old} → {new}.'),
    "ticket.assigned":             ('Tiketi {code} imekabidhiwa: {old} → {new}.', 'Ticket {code} was assigned: {old} → {new}.'),
    "ticket.deleted":              ('Tiketi {code} imefutwa.', 'Ticket {code} was deleted.'),

    # Trash
    "trash.restored":        ('"{name}" imerejeshwa kutoka Trash.', '"{name}" was restored from Trash.'),
    "trash.hard_deleted":    ('"{name}" imefutwa kabisa.', '"{name}" was permanently deleted.'),
    "trash.refunds_created": ('Marejesho {count} yameundwa kwa "{name}".[[ {items}]]', '{count} refund(s) created for "{name}".[[ {items}]]'),
    "trash.cascade_deleted": ('Vitu {count} vinavyohusiana vimefutwa pamoja na "{name}".[[ {items}]]', '{count} related item(s) deleted along with "{name}".[[ {items}]]'),
    "core.purge_soft_deleted": ('"{name}" imefutwa kabisa baada ya siku {days} kwenye Trash.', '"{name}" was permanently deleted after {days} days in Trash.'),

    # System
    "webhook.created":       ('Webhook "{name}" imeundwa.', 'Webhook "{name}" was created.'),
    "webhook.deleted":       ('Webhook "{name}" imefutwa.', 'Webhook "{name}" was deleted.'),
    "system.policy.updated": ('Sera ya mfumo "{name}" imebadilishwa.', 'System policy "{name}" was updated.'),

    # Audit (meta)
    "audit.deleted": ('Kumbukumbu ya kitendo "{name}" imefutwa.[[ Msimamizi wake: {admin}]]', 'Audit log for action "{name}" was deleted.[[ Its admin: {admin}]]'),
    "audit.cleared": ('Kumbukumbu {count} zimefutwa.', '{count} audit logs were cleared.'),
}


class _Params(dict):
    def __missing__(self, key):
        return "\u2014"  # em dash


_OPTIONAL = re.compile(r"\[\[(.*?)\]\]", re.S)
_FIELD = re.compile(r"\{(\w+)\}")
_MAX_LIST = 10


def _is_blank(v):
    return v is None or v == "" or v == 0 or v == [] or v == ()


def _clean_value(v):
    """Orodha -> 'a, b, c' (iliyofupishwa); None/'' -> em dash."""
    if isinstance(v, (list, tuple, set)):
        items = [str(x) for x in v]
        if len(items) > _MAX_LIST:
            return ", ".join(items[:_MAX_LIST]) + f" (+{len(items) - _MAX_LIST})"
        return ", ".join(items)
    return "\u2014" if v in (None, "") else v


def _render_one(tpl, raw):
    def _opt(m):
        inner = m.group(1)
        if any(_is_blank(raw.get(n)) for n in _FIELD.findall(inner)):
            return ""
        return inner

    tpl = _OPTIONAL.sub(_opt, tpl)
    return tpl.format_map(_Params({k: _clean_value(v) for k, v in raw.items()}))


def render_details(action, params=None):
    """Rudisha (sw, en) kutoka kwenye katalogi, au None kama action haipo."""
    tpl = AUDIT_TEMPLATES.get(action)
    if not tpl:
        return None
    raw = params or {}
    try:
        return _render_one(tpl[0], raw), _render_one(tpl[1], raw)
    except Exception:  # placeholder mbaya — usivunje request
        logger.exception("audit: failed to render template for %s", action)
        return None


def _client_ip(request):
    """Only trust XFF if REMOTE_ADDR is a trusted proxy."""
    trusted = getattr(settings, "TRUSTED_PROXY_CIDRS", [])
    meta = getattr(request, "META", {}) if request else {}
    remote = meta.get("REMOTE_ADDR", "")

    if trusted and remote:
        try:
            remote_ip = ipaddress.ip_address(remote)
            is_trusted = any(
                remote_ip in ipaddress.ip_network(cidr, strict=False)
                for cidr in trusted
            )
        except ValueError:
            is_trusted = False

        if is_trusted:
            xff = meta.get("HTTP_X_FORWARDED_FOR", "")
            if xff:
                return xff.split(",")[0].strip()

    return remote or None


def _split_details(details, details_sw, details_en):
    """
    Inarudisha (legacy, sw, en).
    Inashughulikia kama `details` ni dict au string ya kawaida.
    """
    if isinstance(details, dict):
        details_sw = details_sw or details.get("sw") or ""
        details_en = details_en or details.get("en") or ""
        details = ""
    details = details or ""
    details_sw = details_sw or ""
    details_en = details_en or ""
    legacy = details or details_sw or details_en
    return legacy, details_sw, details_en


def log_action(*, request, action, target="", target_id=None,
               details="", details_sw="", details_en="", admin=None,
               params=None):
    """
    Andika audit log. Njia tatu za kutoa maelezo (kutoka bora hadi ya zamani):
      1. params={...}                 -> ujumbe unatengenezwa kwa sw + en kutoka AUDIT_TEMPLATES
      2. details={"sw": "..", "en": ".."} au details_sw=/details_en=
      3. details="..."                -> lugha MOJA tu (inatoa onyo kwenye logs; epuka)
    """
    user = admin or getattr(request, "user", None)
    if user is None or not getattr(user, "is_authenticated", False):
        return None

    meta = getattr(request, "META", {}) if request else {}

    has_explicit_bilingual = isinstance(details, dict) or bool(details_sw) or bool(details_en)
    if params is not None and not has_explicit_bilingual:
        rendered = render_details(action, params)
        if rendered:
            details_sw, details_en = rendered
            details = ""
        else:
            logger.warning(
                "audit: action=%r haipo kwenye AUDIT_TEMPLATES; maelezo yamepotea.",
                action,
            )

    legacy, d_sw, d_en = _split_details(details, details_sw, details_en)

    # Onyo: kuna maelezo lakini lugha moja pekee -> UI haiwezi kuyatafsiri
    if legacy and not (d_sw and d_en):
        logger.warning(
            "audit: action=%r ina maelezo ya lugha moja tu. "
            "Tumia params= au details={'sw':..,'en':..}.", action,
        )
    elif not legacy and not params and action in AUDIT_TEMPLATES:
        logger.info("audit: action=%r haina maelezo (params hazikutolewa).", action)

    return AuditLog.objects.create(
        action=action,
        admin_user=user,
        admin_name=getattr(user, "name", "") or "",
        target=target or "",
        target_id=target_id,
        details=legacy,
        details_sw=d_sw,
        details_en=d_en,
        ip_address=_client_ip(request),
        user_agent=(meta.get("HTTP_USER_AGENT", "") or "")[:255],
        request_path=(getattr(request, "path", "") or "")[:500],
        request_method=(getattr(request, "method", "") or "")[:10],
    )