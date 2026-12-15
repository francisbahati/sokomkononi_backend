"""
Backfill ya details_sw / details_en kwa logs za zamani zenye lugha moja tu.

Inafanya nini:
  * Logs ambazo `details_sw` au `details_en` iko tupu, na maandishi yake
    yanalingana na template ya zamani ya action yake, zinatolewa upya kwa
    sw + en kutoka AUDIT_TEMPLATES ya sasa.
  * Logs za maandishi huru (zilizoandikwa kwa details="..." bila template)
    HAZIGUSWI: hakuna tafsiri ya kuaminika bila kuzitafsiri kwa mkono/AI.
  * Ni salama kuiendesha tena (idempotent). Reverse = hakuna cha kurudisha.

Kumbuka: inaingiza `render_details` kutoka services.audit (kazi safi, haigusi
database). Ukihamisha moduli hiyo, rekebisha import ndani ya backfill().
"""
import re

from django.db import migrations
from django.db.models import Q

BATCH = 1000

# Templates za ZAMANI, zilizohifadhiwa kama zilivyokuwa kabla ya marekebisho.
OLD_TEMPLATES = {'listing.approved': ('Tangazo "{name}" limeidhinishwa.', 'Listing "{name}" was approved.'),
 'listing.rejected': ('Tangazo "{name}" limekataliwa. Sababu: {reason}',
                      'Listing "{name}" was rejected. Reason: {reason}'),
 'listing.deleted': ('Tangazo "{name}" limefutwa.', 'Listing "{name}" was deleted.'),
 'listing.restored': ('Tangazo "{name}" limerudishwa.', 'Listing "{name}" was restored.'),
 'user.suspended': ('Mtumiaji "{name}" amesimamishwa. Sababu: {reason}',
                    'User "{name}" was suspended. Reason: {reason}'),
 'user.activated': ('Mtumiaji "{name}" ameamilishwa.', 'User "{name}" was activated.'),
 'user.verified': ('Mtumiaji "{name}" amethibitishwa.', 'User "{name}" was verified.'),
 'user.deleted': ('Mtumiaji "{name}" amefutwa.', 'User "{name}" was deleted.'),
 'verification.approved': ('Uthibitisho wa "{name}" umekubaliwa.', 'Verification for "{name}" was approved.'),
 'verification.rejected': ('Uthibitisho wa "{name}" umekataliwa. Sababu: {reason}',
                           'Verification for "{name}" was rejected. Reason: {reason}'),
 'verification.created': ('Ombi la uthibitisho "{type}" kwa "{subject}" limeundwa.',
                          'Verification request "{type}" for "{subject}" was created.'),
 'verification.documents_requested': ('Nyaraka zaidi zimeombwa kwa uthibitisho "{name}". Ujumbe: {message}',
                                      'More documents requested for verification "{name}". Message: '
                                      '{message}'),
 'verification.document_uploaded': ('Nyaraka "{filename}" imepakiwa kwa ombi #{request_id}.',
                                    'Document "{filename}" was uploaded for request #{request_id}.'),
 'verification.document_streamed': ('Nyaraka imefikiwa (hifadhi: {storage}).',
                                    'Document accessed (storage: {storage}).'),
 'verification.deleted': ('Ombi la uthibitisho "{name}" limefutwa.',
                          'Verification request "{name}" was deleted.'),
 'dispute.resolved': ('Mgogoro "{name}" umetatuliwa.', 'Dispute "{name}" was resolved.'),
 'deal.cancelled': ('Muamala "{name}" umefutwa.', 'Deal "{name}" was cancelled.'),
 'refund.issued': ('Marejesho yametolewa kwa "{name}".', 'Refund issued for "{name}".'),
 'fee.updated': ('Ada "{name}" imebadilishwa.', 'Fee "{name}" was updated.'),
 'category.created': ('Kategoria "{name}" imeundwa.', 'Category "{name}" was created.'),
 'category.updated': ('Kategoria "{name}" imebadilishwa.', 'Category "{name}" was updated.'),
 'category.deleted': ('Kategoria "{name}" imefutwa.', 'Category "{name}" was deleted.'),
 'announcement.created': ('Tangazo la mfumo "{name}" limeundwa.', 'Announcement "{name}" was created.'),
 'announcement.sent': ('Tangazo la mfumo "{name}" limetumwa.', 'Announcement "{name}" was sent.'),
 'announcement.deleted': ('Tangazo la mfumo "{name}" limefutwa.', 'Announcement "{name}" was deleted.'),
 'content.banner.created': ('Banner "{name}" imeundwa.', 'Banner "{name}" was created.'),
 'content.banner.updated': ('Banner "{name}" imebadilishwa.', 'Banner "{name}" was updated.'),
 'content.banner.deleted': ('Banner "{name}" imefutwa.', 'Banner "{name}" was deleted.'),
 'bundle.created': ('Kifurushi "{name}" kimeundwa.', 'Bundle "{name}" was created.'),
 'bundle.updated': ('Kifurushi "{name}" kimebadilishwa.', 'Bundle "{name}" was updated.'),
 'bundle.deleted': ('Kifurushi "{name}" kimefutwa.', 'Bundle "{name}" was deleted.'),
 'rbac.role.created': ('Role "{name}" imeundwa.', 'Role "{name}" was created.'),
 'rbac.role.updated': ('Role "{name}" imebadilishwa.', 'Role "{name}" was updated.'),
 'rbac.role.deleted': ('Role "{name}" imefutwa.', 'Role "{name}" was deleted.'),
 'rbac.staff.assigned': ('Role "{role}" imepewa "{user}".', 'Role "{role}" was assigned to "{user}".'),
 'rbac.staff.removed': ('Role "{role}" imeondolewa kwa "{user}".',
                        'Role "{role}" was removed from "{user}".'),
 'trash.restored': ('"{name}" imerudishwa kutoka tupio.', '"{name}" was restored from trash.'),
 'trash.hard_deleted': ('"{name}" imefutwa kabisa.', '"{name}" was permanently deleted.'),
 'webhook.created': ('Webhook "{name}" imeundwa.', 'Webhook "{name}" was created.'),
 'webhook.deleted': ('Webhook "{name}" imefutwa.', 'Webhook "{name}" was deleted.'),
 'system.policy.updated': ('Sera ya mfumo "{name}" imebadilishwa.', 'System policy "{name}" was updated.'),
 'audit.deleted': ('Log imefutwa: {name}', 'Log deleted: {name}'),
 'audit.cleared': ('Logs {count} zimefutwa.', 'Cleared {count} audit logs.'),
 'user.updated': ('Mtumiaji "{name}" amebadilishwa. Sehemu: {fields}',
                  'User "{name}" was updated. Fields: {fields}'),
 'user.permanent_deleted': ('Mtumiaji "{name}" amefutwa kabisa. Sababu: {reason}',
                            'User "{name}" was permanently deleted. Reason: {reason}'),
 'listing.disapproved': ('Idhini ya tangazo "{name}" imeondolewa. Sababu: {reason}',
                         'Listing "{name}" was disapproved. Reason: {reason}'),
 'listing.marked_sold': ('Tangazo "{name}" limewekwa kama LIMEUZWA.', 'Listing "{name}" was marked as SOLD.'),
 'listing.request_edit': ('Marekebisho yameombwa kwa tangazo "{name}". Sababu: {reason}',
                          'Edit requested for listing "{name}". Reason: {reason}'),
 'listing.request_payment': ('Malipo yameombwa kwa tangazo "{name}".',
                             'Payment requested for listing "{name}".'),
 'listing.finalize_approved': ('Idhini ya mwisho ya tangazo "{name}" imekamilika.',
                               'Listing "{name}" received final approval.'),
 'listing.bulk_approved': ('Matangazo {count} yameidhinishwa kwa pamoja. IDs: {ids}',
                           'Bulk approved {count} listings. IDs: {ids}'),
 'listing.bulk_rejected': ('Matangazo {count} yamekataliwa kwa pamoja. IDs: {ids}',
                           'Bulk rejected {count} listings. IDs: {ids}'),
 'listing.bulk_deleted': ('Matangazo {count} yamefutwa kwa pamoja. IDs: {ids}',
                          'Bulk deleted {count} listings. IDs: {ids}'),
 'ticket.created': ('Tiketi {code} imeundwa: {name}', 'Ticket {code} was created: {name}'),
 'ticket.message_added': ('Ujumbe umeongezwa kwenye tiketi {code} na {user} (viambatisho: {count}).',
                          'Message added to ticket {code} by {user} (attachments: {count}).'),
 'ticket.attachments_uploaded': ('Viambatisho {count} vimepakiwa kwenye tiketi {code}.',
                                 '{count} attachments were uploaded to ticket {code}.'),
 'ticket.status_changed': ('Hali ya tiketi {code} imebadilishwa: {old} → {new}.',
                           'Status of ticket {code} changed: {old} → {new}.'),
 'ticket.priority_changed': ('Kipaumbele cha tiketi {code} kimebadilishwa: {old} → {new}.',
                             'Priority of ticket {code} changed: {old} → {new}.'),
 'ticket.assigned': ('Tiketi {code} imekabidhiwa: {old} → {new}.',
                     'Ticket {code} was assigned: {old} → {new}.'),
 'ticket.deleted': ('Tiketi {code} imefutwa.', 'Ticket {code} was deleted.'),
 'fee.created': ('Ada "{name}" imeundwa.', 'Fee "{name}" was created.'),
 'fee.deleted': ('Ada "{name}" imefutwa.', 'Fee "{name}" was deleted.'),
 'trash.refunds_created': ('Marejesho {count} yameundwa kwa "{name}": {items}',
                           'Created {count} refund(s) for "{name}": {items}'),
 'trash.cascade_deleted': ('Vitu {count} vinavyohusiana vimefutwa pamoja na "{name}": {items}',
                           'Cascade-deleted {count} related item(s) with "{name}": {items}'),
 'core.purge_soft_deleted': ('"{name}" imefutwa kabisa baada ya siku {days} kwenye kikapu.',
                             '"{name}" was permanently deleted after {days} days in trash.')}

_RX_CACHE = {}
_DASH = "\u2014"


def _compile(tpl):
    if tpl in _RX_CACHE:
        return _RX_CACHE[tpl]
    out, seen = [], set()
    for i, part in enumerate(re.split(r"\{(\w+)\}", tpl)):
        if i % 2 == 0:
            out.append(re.escape(part))
        elif part in seen:
            out.append("(?P=" + part + ")")
        else:
            seen.add(part)
            out.append("(?P<" + part + ">.*?)")
    rx = re.compile("^" + "".join(out) + "$", re.S)
    _RX_CACHE[tpl] = rx
    return rx


def _coerce(v):
    """'—' -> tupu; '0' -> 0 (ili sehemu za hiari kama viambatisho: 0 ziondolewe)."""
    v = v.strip()
    if v == _DASH:
        return ""
    return int(v) if v.isdigit() else v


def _match_old(action, texts):
    tpls = OLD_TEMPLATES.get(action)
    if not tpls:
        return None
    for text in texts:
        for tpl in tpls:
            m = _compile(tpl).match(text.strip())
            if m:
                return {k: _coerce(v) for k, v in m.groupdict().items()}
    return None


# Miundo ya meta-logs iliyoandikwa na views.py ya zamani
_LEGACY_META = [
    ("audit.deleted",
     re.compile(r"^(?:Deleted log: action|Log imefutwa: kitendo)=(\S+) (?:admin|msimamizi)=(.*)$", re.S),
     lambda m: {"name": m.group(1), "admin": m.group(2)}),
    ("audit.cleared",
     re.compile(r"^(?:Cleared (\d+) audit logs|Logs (\d+) zimefutwa)\.?$"),
     lambda m: {"count": m.group(1) or m.group(2)}),
]


def _params_for(action, texts):
    for meta_action, rx, build in _LEGACY_META:
        if action == meta_action:
            for t in texts:
                m = rx.match(t.strip())
                if m:
                    return build(m)
    return _match_old(action, texts)


def backfill(apps, schema_editor):
    from apps.audit.services.audit import render_details

    AuditLog = apps.get_model("audit", "AuditLog")
    qs = AuditLog.objects.filter(Q(details_sw="") | Q(details_en=""))

    fixed, skipped, buf = 0, {}, []
    fields = ["details", "details_sw", "details_en"]
    for log in qs.only("id", "action", *fields).iterator(chunk_size=2000):
        texts = [t for t in (log.details_sw, log.details_en, log.details) if t]
        if not texts:
            continue
        params = _params_for(log.action, texts)
        rendered = render_details(log.action, params) if params is not None else None
        if not rendered:
            skipped[log.action] = skipped.get(log.action, 0) + 1
            continue
        log.details_sw, log.details_en = rendered
        if not log.details:
            log.details = rendered[0]
        buf.append(log)
        if len(buf) >= BATCH:
            AuditLog.objects.bulk_update(buf, fields)
            fixed += len(buf)
            buf = []
    if buf:
        AuditLog.objects.bulk_update(buf, fields)
        fixed += len(buf)

    left = sum(skipped.values())
    print("\n  audit backfill: %d zimesasishwa, %d za maandishi huru zimeachwa." % (fixed, left))
    for action, n in sorted(skipped.items(), key=lambda kv: -kv[1])[:10]:
        print("    - %s: %d" % (action, n))


class Migration(migrations.Migration):
    dependencies = [
        ("audit", "0003_auditlog_details_en_auditlog_details_sw"),
    ]

    operations = [
        migrations.RunPython(backfill, migrations.RunPython.noop),
    ]
