"""Bot Telegram asincrono con notifiche ricche, filtri interattivi e comandi gestione."""

from __future__ import annotations

import asyncio
import html
import logging
import time
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import quote_plus
from zoneinfo import ZoneInfo

import httpx

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from autointerpelli.config import AppConfig
from autointerpelli.db import ROME_TZ, Database
from autointerpelli.engine import ScanEngine
from autointerpelli.matching import is_notice_open, normalize_school_key
from autointerpelli.models import EnrichedNotice, ScanStats

logger = logging.getLogger(__name__)

SOURCE_LABELS: dict[str, str] = {
    "argo_albo": "Albo Pretorio Argo",
    "spaggiari_albo": "Albo Online Spaggiari",
    "nuvola_albo": "Bacheca Nuvola",
    "wordpress": "Sito scuola",
    "generic_html": "Sito scuola",
    "ust_torino": "UST Torino",
    "ust_trapani": "UST Trapani",
}


class InterpelliBot:
    """Gestisce il bot Telegram e lo scheduler periodico delle scansioni."""

    def __init__(self, config: AppConfig, db: Database) -> None:
        self.config = config
        self.db = db
        self.engine = ScanEngine(config, db)
        self._scan_lock = asyncio.Lock()
        self._mute_name_cache: dict[str, str] = {}
        self._consecutive_degraded = 0
        self._in_alert_state = False
        self._last_alert_ts = 0.0
        self._last_drift_alert_ts = 0.0
        self._in_drift_alert = False

    def _is_authorized(self, chat_id: int) -> bool:
        if self.config.admin_chat_id is not None and chat_id == self.config.admin_chat_id:
            return True
        if not self.config.telegram_chat_ids:
            return False
        return chat_id in self.config.telegram_chat_ids

    async def _reject_if_unauthorized(self, update: Update) -> bool:
        chat = update.effective_chat
        if not chat:
            return True
        if self._is_authorized(chat.id):
            return False
        msg = (
            f"⛔ Chat non autorizzata (ID: <code>{chat.id}</code>).\n"
            "Aggiungi questo ID in <code>TELEGRAM_CHAT_IDS</code> nel file <code>.env</code> e riavvia il bot."
        )
        if update.effective_message:
            await update.effective_message.reply_text(msg, parse_mode=ParseMode.HTML)
        return True

    def _zone_label(self, zone_key: str) -> str:
        z = self.config.zones.get(zone_key)
        return z.label if z else zone_key

    def format_notice_html(
        self,
        notice: EnrichedNotice,
        *,
        status: str = "",
        now_local: datetime | None = None,
    ) -> str:
        """Formatta un interpello in HTML pulito per Telegram."""
        classes_badge = " · ".join(html.escape(c) for c in notice.matched_classes) or "Altro"
        zone_lbl = html.escape(self._zone_label(notice.zone_key))
        school_lbl = html.escape(notice.school_name or "Istituto scolastico")
        comune_lbl = html.escape(notice.comune.title()) if notice.comune else ""
        location = f"{school_lbl} ({comune_lbl})" if comune_lbl and comune_lbl.lower() not in school_lbl.lower() else school_lbl

        lines: list[str] = []
        if status == "applied":
            lines.append("✅ <b>CANDIDATA</b>")
        elif status == "saved":
            lines.append("⭐ <b>DA FARE</b>")

        lines.extend(
            [
                f"🔔 <b>[{classes_badge}]</b> · {zone_lbl}",
                f"🏫 <b>{location}</b>",
                f"📌 {html.escape(notice.title)}",
            ]
        )
        if notice.deadline:
            now = now_local or datetime.now(ROME_TZ)
            expired = bool(notice.deadline_dt) and not is_notice_open(notice.published_date, notice.deadline_dt, now)
            suffix = " · ⚪ <i>Scaduto</i>" if expired else ""
            lines.append(f"⏰ <b>Scadenza:</b> {html.escape(notice.deadline)}{suffix}")
        if notice.hours_info:
            lines.append(f"🕒 <b>Dettagli:</b> {html.escape(notice.hours_info)}")
        if notice.published_at:
            lines.append(f"📅 <b>Pubblicato:</b> {html.escape(notice.published_at)}")

        src_lbl = SOURCE_LABELS.get(notice.source_type, notice.source_type)
        lines.append(f"🔎 <i>Fonte: {html.escape(src_lbl)}</i>")
        if notice.apply_url and notice.apply_url.startswith("mailto:"):
            email = html.escape(notice.apply_url[7:])
            lines.append(f"✉️ <b>Invio domanda:</b> <code>{email}</code> <i>(tocca per copiare)</i>")

        return "\n".join(lines)

    def _maps_url(self, notice: EnrichedNotice) -> str:
        """Costruisce il link Google Maps per verificare subito la posizione della scuola."""
        name = (notice.school_name or "").strip()
        if not name or name.upper().startswith("UST "):
            return ""
        parts = [name]
        if notice.comune and notice.comune.lower() not in name.lower():
            parts.append(notice.comune)
        if notice.provincia and notice.provincia.lower() not in " ".join(parts).lower():
            parts.append(notice.provincia)
        query = quote_plus(" ".join(parts))
        return f"https://www.google.com/maps/search/?api=1&query={query}"

    def build_notice_keyboard(self, notice: EnrichedNotice, *, status: str = "") -> InlineKeyboardMarkup:
        """Costruisce i pulsanti inline per aprire avviso, candidarsi, mappa, stato e silenziamento."""
        row1: list[InlineKeyboardButton] = [
            InlineKeyboardButton("📄 Apri avviso", url=notice.url),
        ]
        if notice.apply_url and notice.apply_url.startswith(("http://", "https://")):
            row1.append(InlineKeyboardButton("📝 Candidatura", url=notice.apply_url))
        maps_url = self._maps_url(notice)
        if maps_url:
            row1.append(InlineKeyboardButton("📍 Mappa", url=maps_url))

        rows: list[list[InlineKeyboardButton]] = [row1]
        if notice.db_id is not None:
            saved_lbl = "⭐ Rimuovi da fare" if status == "saved" else "⭐ Da fare"
            applied_lbl = "↩️ Non candidata" if status == "applied" else "✅ Candidata"
            rows.append(
                [
                    InlineKeyboardButton(saved_lbl, callback_data=f"st:{notice.db_id}:saved"),
                    InlineKeyboardButton(applied_lbl, callback_data=f"st:{notice.db_id}:applied"),
                ]
            )

        skey = normalize_school_key(notice.school_code, notice.school_name, notice.title)[:40]
        self._mute_name_cache[skey] = notice.school_name or skey
        rows.append([InlineKeyboardButton("🔕 Silenzia scuola", callback_data=f"mute:{skey}")])
        return InlineKeyboardMarkup(rows)

    async def _deliver_notices(
        self,
        bot: Any,
        notices: list[EnrichedNotice],
    ) -> int:
        sent_count = 0
        default_classes = list(self.config.target_classes)
        default_zones = self.config.active_zone_keys()

        for notice in notices:
            skey = normalize_school_key(notice.school_code, notice.school_name, notice.title)[:40]
            text = self.format_notice_html(notice)
            kb = self.build_notice_keyboard(notice)
            delivered_any = False

            for chat_id in self.config.telegram_chat_ids:
                cls_prefs, zone_prefs = self.db.get_chat_prefs(chat_id, default_classes, default_zones)
                if notice.zone_key not in zone_prefs:
                    continue
                if not any(c in cls_prefs for c in notice.matched_classes):
                    continue
                if self.db.is_school_muted(chat_id, skey):
                    continue
                try:
                    await bot.send_message(
                        chat_id=chat_id,
                        text=text,
                        parse_mode=ParseMode.HTML,
                        reply_markup=kb,
                        disable_web_page_preview=True,
                    )
                    sent_count += 1
                    delivered_any = True
                except Exception as exc:
                    logger.error("Errore invio Telegram a chat %s: %s", chat_id, exc)

            if delivered_any and notice.db_id is not None:
                self.db.mark_notified(notice.db_id)

        return sent_count

    async def _run_scan_and_notify(self, bot: Any, *, manual_chat_id: int | None = None) -> ScanStats:
        async with self._scan_lock:
            to_notify, _, stats = await self.engine.run_scan()

        if stats.first_run:
            summary = (
                "✅ <b>AutoInterpelli avviato!</b>\n"
                f"Prima scansione completata in {stats.duration_s}s ({stats.schools_scanned} istituti + {stats.ust_sources_scanned} UST).\n"
                f"Avvisi già pubblicati indicizzati in silenzio: <b>{stats.matched_total}</b>.\n"
                "Da ora in poi riceverai subito ogni nuovo interpello!"
            )
            targets = [manual_chat_id] if manual_chat_id else self.config.telegram_chat_ids
            for cid in targets:
                try:
                    await bot.send_message(chat_id=cid, text=summary, parse_mode=ParseMode.HTML)
                except Exception as exc:
                    logger.error("Errore invio startup summary a %s: %s", cid, exc)
            return stats

        if to_notify:
            await self._deliver_notices(bot, to_notify)
        elif manual_chat_id is not None:
            await bot.send_message(
                chat_id=manual_chat_id,
                text=(
                    f"✅ Scansione completata in {stats.duration_s}s.\n"
                    f"Scuole controllate: {stats.schools_scanned} · Nuovi interpelli rilevanti: <b>0</b>."
                ),
                parse_mode=ParseMode.HTML,
            )
        return stats

    async def _ping_heartbeat(self, *, failed: bool = False, summary: str = "") -> None:
        """Invia il battito cardiaco (o /fail) a un servizio esterno tipo Healthchecks.io."""
        if not self.config.heartbeat_url:
            return
        url = f"{self.config.heartbeat_url}/fail" if failed else self.config.heartbeat_url
        payload = summary[:500].encode("utf-8") if summary else b""
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.post(url, content=payload)
                if resp.status_code >= 400:
                    logger.warning("Heartbeat ping HTTP %s su %s", resp.status_code, url)
        except Exception as exc:
            logger.warning("Errore invio heartbeat: %s", exc)

    async def _notify_admin(
        self,
        bot: Any,
        text: str,
        *,
        respect_cooldown: bool = True,
    ) -> bool:
        """Invia un alert tecnico all'admin (con cooldown di 6h sugli alert ripetuti)."""
        if self.config.admin_chat_id is None:
            return False
        now = time.monotonic()
        if respect_cooldown and self._last_alert_ts > 0 and (now - self._last_alert_ts) < 21600:
            return False
        try:
            await bot.send_message(
                chat_id=self.config.admin_chat_id,
                text=text,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
            if respect_cooldown:
                self._last_alert_ts = now
            return True
        except Exception as exc:
            logger.warning("Errore invio alert admin (%s): %s", self.config.admin_chat_id, exc)
            return False

    async def scheduled_scan_job(self, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Job periodico schedulato da python-telegram-bot."""
        if not self.config.telegram_chat_ids:
            logger.warning("TELEGRAM_CHAT_IDS vuoto: nessuna chat a cui notificare.")
            return
        try:
            stats = await self._run_scan_and_notify(context.bot)
        except Exception as exc:
            logger.exception("Errore durante scansione periodica: %s", exc)
            await self._ping_heartbeat(failed=True, summary=f"{type(exc).__name__}: {exc}")
            err_msg = (
                "🚨 <b>AutoInterpelli — Errore scansione periodica</b>\n"
                f"<code>{html.escape(f'{type(exc).__name__}: {exc}'[:400])}</code>"
            )
            if await self._notify_admin(context.bot, err_msg, respect_cooldown=True):
                self._in_alert_state = True
            return

        school_err_ratio = (stats.schools_errors / stats.schools_scanned) if stats.schools_scanned else 0.0
        ust_all_failed = stats.ust_sources_scanned > 0 and stats.ust_errors >= stats.ust_sources_scanned
        degraded = (stats.schools_scanned > 0 and school_err_ratio >= 0.40) or ust_all_failed

        if degraded:
            self._consecutive_degraded += 1
            summary = (
                f"Degraded ({self._consecutive_degraded}): schools_err={stats.schools_errors}/{stats.schools_scanned}, "
                f"ust_err={stats.ust_errors}/{stats.ust_sources_scanned}, duration={stats.duration_s}s"
            )
            if self._consecutive_degraded >= 2:
                await self._ping_heartbeat(failed=True, summary=summary)
                alert_text = (
                    "⚠️ <b>AutoInterpelli — Degrado scansioni consecutivi</b>\n"
                    f"• Scuole in errore: <b>{stats.schools_errors}/{stats.schools_scanned}</b>\n"
                    f"• UST in errore: <b>{stats.ust_errors}/{stats.ust_sources_scanned}</b>\n"
                    f"• Scansioni degradate di fila: <b>{self._consecutive_degraded}</b>\n"
                    f"• Durata ultima scansione: {stats.duration_s}s"
                )
                if await self._notify_admin(context.bot, alert_text, respect_cooldown=True):
                    self._in_alert_state = True
            else:
                await self._ping_heartbeat(failed=False, summary=summary)
        else:
            had_alert = self._in_alert_state
            self._consecutive_degraded = 0
            summary = (
                f"OK: matched={stats.matched_total}, new={stats.new_stored}, "
                f"schools={stats.schools_scanned} (err={stats.schools_errors}), "
                f"ust={stats.ust_sources_scanned} (err={stats.ust_errors}), duration={stats.duration_s}s"
            )
            await self._ping_heartbeat(failed=False, summary=summary)
            if had_alert:
                self._in_alert_state = False
                self._last_alert_ts = 0.0
                recovery_text = (
                    "✅ <b>AutoInterpelli — Scansioni ripristinate</b>\n"
                    f"• Scuole controllate: {stats.schools_scanned} (errori: {stats.schools_errors})\n"
                    f"• UST controllati: {stats.ust_sources_scanned} (errori: {stats.ust_errors})\n"
                    f"• Durata: {stats.duration_s}s"
                )
                await self._notify_admin(context.bot, recovery_text, respect_cooldown=False)

        if stats.drift_alerts:
            now_m = time.monotonic()
            if self._last_drift_alert_ts == 0.0 or (now_m - self._last_drift_alert_ts) >= 21600:
                lines = ["🔎 <b>AutoInterpelli — Possibile parser drift silenzioso</b>"]
                for alert in stats.drift_alerts:
                    reason_lbl = "0 elementi" if alert.reason == "zero_items" else "calo anomalo"
                    lines.append(
                        f"• <code>{html.escape(alert.connector)}</code>: <b>{alert.current_items}</b> item "
                        f"(mediana 7g: {alert.baseline_median:.0f}, vuote: {alert.sources_empty}/{alert.sources_ok}, "
                        f"{reason_lbl} x{alert.consecutive_anomalies})"
                    )
                if await self._notify_admin(context.bot, "\n".join(lines), respect_cooldown=False):
                    self._last_drift_alert_ts = now_m
                    self._in_drift_alert = True
        elif self._in_drift_alert:
            self._in_drift_alert = False
            self._last_drift_alert_ts = 0.0
            await self._notify_admin(
                context.bot,
                "✅ <b>AutoInterpelli — Parser drift rientrato</b>\nI connettori sono tornati in linea con la baseline.",
                respect_cooldown=False,
            )

    async def check_reminders_job(self, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Invia un promemoria 2-3 ore prima della scadenza per gli interpelli salvati in 'Da fare'."""
        try:
            now_rome = datetime.now(ROME_TZ)
            now_iso = now_rome.strftime("%Y-%m-%dT%H:%M")
            window_end_iso = (now_rome + timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M")
            due: list[tuple[int, EnrichedNotice]] = self.db.get_due_reminders(now_iso, window_end_iso)

            if now_rome.hour >= 9:
                today_eod = now_rome.strftime("%Y-%m-%dT23:59")
                seen_pairs = {(cid, n.db_id) for cid, n in due}
                for cid, n in self.db.get_due_reminders(today_eod, today_eod):
                    if (cid, n.db_id) not in seen_pairs:
                        due.append((cid, n))

            for chat_id, notice in due:
                if self.config.telegram_chat_ids and chat_id not in self.config.telegram_chat_ids:
                    continue
                try:
                    text = (
                        "⏰ <b>PROMEMORIA SCADENZA!</b>\n"
                        "Sta per scadere un interpello salvato in ⭐ <i>Da fare</i>:\n\n"
                        + self.format_notice_html(notice, status="saved", now_local=now_rome)
                    )
                    await context.bot.send_message(
                        chat_id=chat_id,
                        text=text,
                        parse_mode=ParseMode.HTML,
                        reply_markup=self.build_notice_keyboard(notice, status="saved"),
                        disable_web_page_preview=True,
                    )
                    if notice.db_id is not None:
                        self.db.mark_reminded(chat_id, notice.db_id)
                except Exception as exc:
                    logger.error("Errore invio promemoria a chat %s: %s", chat_id, exc)
        except Exception as exc:
            logger.exception("Errore job promemoria scadenze: %s", exc)
            err_msg = (
                "🚨 <b>AutoInterpelli — Errore job promemoria</b>\n"
                f"<code>{html.escape(f'{type(exc).__name__}: {exc}'[:400])}</code>"
            )
            await self._notify_admin(context.bot, err_msg, respect_cooldown=True)

    # --- Handlers comandi ---

    async def cmd_id(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat = update.effective_chat
        if chat and update.effective_message:
            await update.effective_message.reply_text(
                f"🆔 Il tuo Chat ID è: <code>{chat.id}</code>",
                parse_mode=ParseMode.HTML,
            )

    async def cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if await self._reject_if_unauthorized(update):
            return
        chat = update.effective_chat
        assert chat is not None
        cls_prefs, zone_prefs = self.db.get_chat_prefs(
            chat.id, self.config.target_classes, self.config.active_zone_keys()
        )
        zone_names = ", ".join(self._zone_label(z) for z in zone_prefs) or "nessuna"
        msg = (
            "👋 <b>Benvenuta su AutoInterpelli!</b>\n"
            f"Controllo ogni <b>{self.config.scraping.scan_interval_minutes} minuti</b> gli albi delle scuole e gli UST.\n\n"
            f"📚 <b>Classi attive:</b> {', '.join(cls_prefs) or 'nessuna'}\n"
            f"📍 <b>Zone attive:</b> {html.escape(zone_names)}\n\n"
            "<b>Comandi disponibili:</b>\n"
            "/aperti — solo interpelli ancora aperti (per scadenza)\n"
            "/ultimi — ultimi 10 interpelli recenti\n"
            "/salvati — interpelli segnati come 'Da fare'\n"
            "/classi — attiva/disattiva classi di concorso\n"
            "/zone — attiva/disattiva Torino città / Trapani\n"
            "/silenziate — gestisci scuole silenziate\n"
            "/scan — avvia una scansione immediata\n"
            "/stato — stato sistema e copertura scuole\n"
            "/id — mostra il tuo Chat ID"
        )
        await update.effective_message.reply_text(msg, parse_mode=ParseMode.HTML)  # type: ignore[union-attr]

    async def cmd_aperti(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if await self._reject_if_unauthorized(update):
            return
        chat = update.effective_chat
        assert chat is not None
        cls_prefs, zone_prefs = self.db.get_chat_prefs(
            chat.id, self.config.target_classes, self.config.active_zone_keys()
        )
        notices = self.db.get_open_notices(limit=25, classes=cls_prefs, zones=zone_prefs)
        visible: list[EnrichedNotice] = []
        for n in notices:
            skey = normalize_school_key(n.school_code, n.school_name, n.title)[:40]
            if not self.db.is_school_muted(chat.id, skey):
                visible.append(n)
            if len(visible) >= 15:
                break

        if not visible:
            await update.effective_message.reply_text(  # type: ignore[union-attr]
                "🟢 Al momento non ci sono interpelli aperti per le classi e zone attive."
            )
            return

        await update.effective_message.reply_text(  # type: ignore[union-attr]
            f"🟢 <b>Interpelli aperti ora: {len(visible)}</b> (ordinati per scadenza)",
            parse_mode=ParseMode.HTML,
        )
        for n in visible:
            status = self.db.get_notice_status(chat.id, n.db_id) if n.db_id is not None else ""
            await update.effective_message.reply_text(
                self.format_notice_html(n, status=status),
                parse_mode=ParseMode.HTML,
                reply_markup=self.build_notice_keyboard(n, status=status),
                disable_web_page_preview=True,
            )

    async def cmd_ultimi(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if await self._reject_if_unauthorized(update):
            return
        chat = update.effective_chat
        assert chat is not None
        cls_prefs, zone_prefs = self.db.get_chat_prefs(
            chat.id, self.config.target_classes, self.config.active_zone_keys()
        )
        notices = self.db.get_recent_notices(limit=15, classes=cls_prefs, zones=zone_prefs)
        visible: list[EnrichedNotice] = []
        for n in notices:
            skey = normalize_school_key(n.school_code, n.school_name, n.title)[:40]
            if not self.db.is_school_muted(chat.id, skey):
                visible.append(n)
            if len(visible) >= 10:
                break

        if not visible:
            await update.effective_message.reply_text("Nessun interpello compatibile trovato finora.")  # type: ignore[union-attr]
            return

        for n in reversed(visible):
            status = self.db.get_notice_status(chat.id, n.db_id) if n.db_id is not None else ""
            await update.effective_message.reply_text(
                self.format_notice_html(n, status=status),
                parse_mode=ParseMode.HTML,
                reply_markup=self.build_notice_keyboard(n, status=status),
                disable_web_page_preview=True,
            )

    async def cmd_salvati(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if await self._reject_if_unauthorized(update):
            return
        chat = update.effective_chat
        assert chat is not None
        saved = self.db.get_notices_by_status(chat.id, "saved", limit=15)
        applied_cnt = len(self.db.get_notices_by_status(chat.id, "applied", limit=500))
        if not saved:
            await update.effective_message.reply_text(  # type: ignore[union-attr]
                f"⭐ Nessun interpello salvato come 'Da fare'.\n✅ Candidature segnate finora: <b>{applied_cnt}</b>",
                parse_mode=ParseMode.HTML,
            )
            return

        await update.effective_message.reply_text(  # type: ignore[union-attr]
            f"⭐ <b>Interpelli da fare: {len(saved)}</b> (✅ già candidata: <b>{applied_cnt}</b>)",
            parse_mode=ParseMode.HTML,
        )
        for n in reversed(saved):
            await update.effective_message.reply_text(
                self.format_notice_html(n, status="saved"),
                parse_mode=ParseMode.HTML,
                reply_markup=self.build_notice_keyboard(n, status="saved"),
                disable_web_page_preview=True,
            )

    def _build_classes_keyboard(self, enabled: list[str]) -> InlineKeyboardMarkup:
        buttons = []
        for code in self.config.target_classes:
            icon = "✅" if code in enabled else "⬜"
            buttons.append(InlineKeyboardButton(f"{icon} {code}", callback_data=f"toggle_cls:{code}"))
        rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
        return InlineKeyboardMarkup(rows)

    async def cmd_classi(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if await self._reject_if_unauthorized(update):
            return
        chat = update.effective_chat
        assert chat is not None
        cls_prefs, _ = self.db.get_chat_prefs(
            chat.id, self.config.target_classes, self.config.active_zone_keys()
        )
        await update.effective_message.reply_text(  # type: ignore[union-attr]
            "📚 <b>Seleziona le classi di concorso da ricevere:</b>",
            parse_mode=ParseMode.HTML,
            reply_markup=self._build_classes_keyboard(cls_prefs),
        )

    def _build_zones_keyboard(self, enabled: list[str]) -> InlineKeyboardMarkup:
        rows = []
        for zkey in self.config.active_zone_keys():
            icon = "✅" if zkey in enabled else "⬜"
            lbl = self._zone_label(zkey)
            rows.append([InlineKeyboardButton(f"{icon} {lbl}", callback_data=f"toggle_zone:{zkey}")])
        return InlineKeyboardMarkup(rows)

    async def cmd_zone(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if await self._reject_if_unauthorized(update):
            return
        chat = update.effective_chat
        assert chat is not None
        _, zone_prefs = self.db.get_chat_prefs(
            chat.id, self.config.target_classes, self.config.active_zone_keys()
        )
        await update.effective_message.reply_text(  # type: ignore[union-attr]
            "📍 <b>Seleziona le zone da monitorare:</b>",
            parse_mode=ParseMode.HTML,
            reply_markup=self._build_zones_keyboard(zone_prefs),
        )

    async def cmd_silenziate(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if await self._reject_if_unauthorized(update):
            return
        chat = update.effective_chat
        assert chat is not None
        muted = self.db.get_muted_schools(chat.id)
        if not muted:
            await update.effective_message.reply_text("🔕 Nessuna scuola silenziata.")  # type: ignore[union-attr]
            return
        rows = [
            [InlineKeyboardButton(f"🔔 Riattiva: {name[:32]}", callback_data=f"unmute:{skey[:40]}")]
            for skey, name in muted
        ]
        await update.effective_message.reply_text(  # type: ignore[union-attr]
            "🔕 <b>Scuole silenziate</b> (tocca per riattivare):",
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup(rows),
        )

    async def cmd_stato(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if await self._reject_if_unauthorized(update):
            return
        schools = self.db.get_schools(self.config.active_zone_keys())
        by_zone: dict[str, int] = {}
        unreachable = 0
        for s in schools:
            by_zone[s.zone_key] = by_zone.get(s.zone_key, 0) + 1
            if s.consecutive_errors >= 3:
                unreachable += 1
        zone_lines = "\n".join(
            f"  • {html.escape(self._zone_label(zk))}: <b>{cnt}</b> istituti"
            for zk, cnt in by_zone.items()
        )
        last_scan = self.db.get_meta("last_scan_at", "mai")
        last_dur = self.db.get_meta("last_scan_duration_s", "-")
        total_notices = self.db.count_notices(only_matched=True)
        msg = (
            "📊 <b>Stato AutoInterpelli</b>\n"
            f"🕒 Ultima scansione: <code>{html.escape(last_scan)}</code> ({last_dur}s)\n"
            f"🏫 Scuole monitorate ({len(schools)} totali):\n{zone_lines}\n"
            f"⚠️ Scuole con errori ripetuti (≥3): <b>{unreachable}</b>\n"
            f"📌 Interpelli rilevanti in archivio: <b>{total_notices}</b>"
        )
        await update.effective_message.reply_text(msg, parse_mode=ParseMode.HTML)  # type: ignore[union-attr]

    async def cmd_scan(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if await self._reject_if_unauthorized(update):
            return
        chat = update.effective_chat
        assert chat is not None
        if self._scan_lock.locked():
            await update.effective_message.reply_text("⏳ Scansione già in corso, attendi qualche secondo...")  # type: ignore[union-attr]
            return
        await update.effective_message.reply_text("🔎 Avvio scansione immediata...")  # type: ignore[union-attr]
        await self._run_scan_and_notify(context.bot, manual_chat_id=chat.id)

    async def handle_callback(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        if not query or not query.message:
            return
        chat_id = query.message.chat_id
        if not self._is_authorized(chat_id):
            await query.answer("Non autorizzato", show_alert=True)
            return

        data = query.data or ""
        if data.startswith("toggle_cls:"):
            code = data.split(":", 1)[1]
            cls_prefs, _ = self.db.get_chat_prefs(
                chat_id, self.config.target_classes, self.config.active_zone_keys()
            )
            if code in cls_prefs:
                cls_prefs.remove(code)
            else:
                cls_prefs.append(code)
            self.db.set_chat_prefs(chat_id, enabled_classes=cls_prefs)
            await query.edit_message_reply_markup(reply_markup=self._build_classes_keyboard(cls_prefs))
            await query.answer(f"Classi aggiornate: {', '.join(cls_prefs) or 'nessuna'}")

        elif data.startswith("toggle_zone:"):
            zkey = data.split(":", 1)[1]
            _, zone_prefs = self.db.get_chat_prefs(
                chat_id, self.config.target_classes, self.config.active_zone_keys()
            )
            if zkey in zone_prefs:
                zone_prefs.remove(zkey)
            else:
                zone_prefs.append(zkey)
            self.db.set_chat_prefs(chat_id, enabled_zones=zone_prefs)
            await query.edit_message_reply_markup(reply_markup=self._build_zones_keyboard(zone_prefs))
            await query.answer("Zone aggiornate")

        elif data.startswith("st:"):
            parts = data.split(":")
            if len(parts) == 3 and parts[1].isdigit() and parts[2] in ("saved", "applied"):
                notice_id = int(parts[1])
                target_status = parts[2]
                cur_status = self.db.get_notice_status(chat_id, notice_id)
                new_status = "" if cur_status == target_status else target_status
                self.db.set_notice_status(chat_id, notice_id, new_status)
                notice = self.db.get_notice_by_id(notice_id)
                if notice:
                    await query.edit_message_text(
                        self.format_notice_html(notice, status=new_status),
                        parse_mode=ParseMode.HTML,
                        reply_markup=self.build_notice_keyboard(notice, status=new_status),
                        disable_web_page_preview=True,
                    )
                if new_status == "applied":
                    await query.answer("Segnata come candidata ✅")
                elif new_status == "saved":
                    await query.answer("Salvata in Da fare ⭐")
                else:
                    await query.answer("Stato rimosso")

        elif data.startswith("mute:"):
            skey = data.split(":", 1)[1]
            sname = self._mute_name_cache.get(skey, skey)
            self.db.mute_school(chat_id, skey, sname)
            await query.answer(f"Scuola silenziata: {sname[:40]}", show_alert=True)

        elif data.startswith("unmute:"):
            skey = data.split(":", 1)[1]
            self.db.unmute_school(chat_id, skey)
            muted = self.db.get_muted_schools(chat_id)
            if not muted:
                await query.edit_message_text("🔔 Tutte le scuole sono ora attive.")
            else:
                rows = [
                    [InlineKeyboardButton(f"🔔 Riattiva: {name[:32]}", callback_data=f"unmute:{k[:40]}")]
                    for k, name in muted
                ]
                await query.edit_message_reply_markup(reply_markup=InlineKeyboardMarkup(rows))
            await query.answer("Scuola riattivata")

    async def handle_feedback_text(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if await self._reject_if_unauthorized(update):
            return
        chat = update.effective_chat
        msg = update.effective_message
        if not chat or not msg or not msg.text:
            return
        text = msg.text.strip()
        if not text:
            return
        user = update.effective_user
        sender_name = " ".join(p for p in [user.first_name if user else "", user.last_name if user else ""] if p) or (
            user.username if user and user.username else str(chat.id)
        )
        self.db.save_feedback(chat.id, sender_name, text)
        logger.info("Richiesta ricevuta in chat da %s (%s): %s", sender_name, chat.id, text)
        if self.config.admin_chat_id is not None and chat.id != self.config.admin_chat_id:
            try:
                await context.bot.send_message(
                    chat_id=self.config.admin_chat_id,
                    text=(
                        f"💬 <b>Messaggio in chat da {html.escape(sender_name)}</b> "
                        f"(<code>{chat.id}</code>):\n{html.escape(text)}"
                    ),
                    parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                )
            except Exception as exc:
                logger.warning("Errore inoltro feedback ad admin: %s", exc)
        await msg.reply_text(
            "📝 <b>Messaggio ricevuto e salvato!</b>\n"
            "Ho annotato la tua richiesta così la possiamo aggiungere "
            "(puoi anche avvisare Lori direttamente se è urgente). "
            "Se ti viene in mente altro scrivi pure qui!",
            parse_mode=ParseMode.HTML,
        )

    async def _post_init(self, app: Application) -> None:
        commands = [
            BotCommand("aperti", "Solo interpelli ancora aperti (per scadenza)"),
            BotCommand("ultimi", "Ultimi 10 interpelli recenti"),
            BotCommand("salvati", "Interpelli segnati come Da fare"),
            BotCommand("classi", "Attiva/disattiva EEEE, ADEE, A011, A012, ADSS"),
            BotCommand("zone", "Attiva/disattiva Torino città e Trapani"),
            BotCommand("silenziate", "Gestisci scuole silenziate"),
            BotCommand("scan", "Avvia un controllo immediato"),
            BotCommand("stato", "Stato del bot e scuole monitorate"),
            BotCommand("help", "Guida a tutti i comandi"),
        ]
        try:
            await app.bot.set_my_commands(commands)
        except Exception as exc:
            logger.warning("Impossibile impostare menu comandi Telegram: %s", exc)

    def run_forever(self) -> None:
        """Avvia il bot Telegram in polling con JobQueue periodico."""
        if not self.config.telegram_bot_token:
            raise RuntimeError(
                "TELEGRAM_BOT_TOKEN mancante! Configuralo in .env prima di avviare `autointerpelli run`."
            )

        app = Application.builder().token(self.config.telegram_bot_token).post_init(self._post_init).build()
        app.add_handler(CommandHandler("id", self.cmd_id))
        app.add_handler(CommandHandler(["start", "help"], self.cmd_start))
        app.add_handler(CommandHandler("aperti", self.cmd_aperti))
        app.add_handler(CommandHandler("ultimi", self.cmd_ultimi))
        app.add_handler(CommandHandler("salvati", self.cmd_salvati))
        app.add_handler(CommandHandler("classi", self.cmd_classi))
        app.add_handler(CommandHandler("zone", self.cmd_zone))
        app.add_handler(CommandHandler("silenziate", self.cmd_silenziate))
        app.add_handler(CommandHandler("stato", self.cmd_stato))
        app.add_handler(CommandHandler("scan", self.cmd_scan))
        app.add_handler(CallbackQueryHandler(self.handle_callback))
        app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self.handle_feedback_text))

        interval_s = max(60, self.config.scraping.scan_interval_minutes * 60)
        if app.job_queue is not None:
            app.job_queue.run_repeating(
                self.scheduled_scan_job,
                interval=interval_s,
                first=10,
                name="periodic_scan",
            )
            app.job_queue.run_repeating(
                self.check_reminders_job,
                interval=900,
                first=60,
                name="deadline_reminders",
            )
        else:
            logger.warning("JobQueue non disponibile: le scansioni periodiche non verranno schedulate.")

        logger.info(
            "Bot Telegram avviato (intervallo scansione: %d min, chat autorizzate: %s)",
            self.config.scraping.scan_interval_minutes,
            self.config.telegram_chat_ids,
        )
        app.run_polling(allowed_updates=Update.ALL_TYPES)
