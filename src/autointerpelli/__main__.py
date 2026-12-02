"""Entrypoint CLI: `autointerpelli discover | scan | run`."""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys

from autointerpelli.config import load_config
from autointerpelli.db import Database
from autointerpelli.discovery import discover_schools
from autointerpelli.engine import ScanEngine
from autointerpelli.telegram_bot import InterpelliBot


def _setup_logging(level_name: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level_name.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    # Riduci rumore HTTP di librerie terze
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logging.getLogger("telegram").setLevel(logging.WARNING)


def _cmd_discover(config_file: str | None) -> int:
    cfg = load_config(config_file)
    _setup_logging(cfg.log_level)
    db = Database(cfg.db_path)
    try:
        stats = asyncio.run(discover_schools(cfg, db))
        print(f"=== Discovery completata in {stats.duration_s}s ===")
        for zkey, cnt in stats.total_by_zone.items():
            lbl = cfg.zones[zkey].label if zkey in cfg.zones else zkey
            with_web = stats.with_website_by_zone.get(zkey, 0)
            print(f"  - {lbl}: {cnt} istituti (con sito: {with_web})")
        print("Connettori rilevati:")
        for conn, cnt in sorted(stats.connectors_count.items(), key=lambda x: -x[1]):
            print(f"  - {conn}: {cnt}")
        if stats.unreachable_count:
            print(f"Senza sito raggiungibile: {stats.unreachable_count}")
        return 0
    finally:
        db.close()


def _cmd_scan(config_file: str | None, dry_run: bool, limit: int | None) -> int:
    cfg = load_config(config_file)
    _setup_logging(cfg.log_level)
    db = Database(cfg.db_path)
    try:
        engine = ScanEngine(cfg, db)
        to_notify, all_matched, stats = asyncio.run(engine.run_scan(limit_schools=limit))

        print(f"=== Scansione completata in {stats.duration_s}s ===")
        print(
            f"Scuole: {stats.schools_scanned} (errori: {stats.schools_errors}) | "
            f"UST: {stats.ust_sources_scanned} (errori: {stats.ust_errors})"
        )
        print(
            f"Elementi letti: {stats.raw_items_seen} | Candidati: {stats.candidates_checked} | "
            f"Match rilevanti: {stats.matched_total} (deduplicati: {stats.deduplicated}, nuovi: {stats.new_stored})"
        )
        if stats.first_run:
            print("Modalità primo avvio silenzioso: db inizializzato (seeded=1).")

        if stats.drift_alerts:
            print("\n⚠️  Possibile parser drift silenzioso:")
            for alert in stats.drift_alerts:
                print(
                    f"  - {alert.connector}: {alert.current_items} item "
                    f"(mediana 7g={alert.baseline_median}, vuote={alert.sources_empty}/{alert.sources_ok}, {alert.reason})"
                )

        shown = all_matched if dry_run else to_notify
        if shown:
            print(f"\n--- Avvisi trovati ({len(shown)}) ---")
            for n in shown[:25]:
                cls_str = ",".join(n.matched_classes)
                print(f"[{cls_str}] ({n.zone_key}) {n.school_name} | {n.title[:90]} -> {n.url}")
                if n.deadline or n.hours_info or n.apply_url:
                    print(f"   scadenza={n.deadline or '-'} | dettagli={n.hours_info or '-'} | candidatura={n.apply_url or '-'}")

        if not dry_run and to_notify and cfg.telegram_bot_token and cfg.telegram_chat_ids:
            bot = InterpelliBot(cfg, db)
            from telegram import Bot

            async def _send() -> int:
                async with Bot(cfg.telegram_bot_token) as tg_bot:
                    return await bot._deliver_notices(tg_bot, to_notify)

            sent = asyncio.run(_send())
            print(f"Notifiche Telegram inviate: {sent}")
        return 0
    finally:
        db.close()


def _cmd_doctor(config_file: str | None) -> int:
    cfg = load_config(config_file)
    _setup_logging(cfg.log_level)
    db = Database(cfg.db_path)
    try:
        summary = db.get_connector_health_summary()
        stale_empty = db.get_stale_empty_schools(min_empty_scans=48)
        erroring = db.get_erroring_schools(min_errors=5)

        print("=== AutoInterpelli Doctor ===")
        last_scan = db.get_meta("last_scan_at") or "mai"
        print(f"Ultima scansione: {last_scan}")

        if not summary:
            print("Nessuna telemetria connettori ancora registrata (esegui almeno una scansione completa).")
        else:
            print("\nConnettori (ultimi 7 giorni):")
            for row in summary:
                print(
                    f"  - {row['connector']:<16} status={row['status']:<10} "
                    f"items={row['latest_items']:<5} median7d={row['median_7d']:<6} "
                    f"ok={row['sources_ok']} empty={row['sources_empty']} err={row['error_count']} "
                    f"runs={row['runs_7d']}"
                )

        print(f"\nScuole sempre vuote (>=48 scan): {len(stale_empty)}")
        for s in stale_empty[:10]:
            print(f"  - {s.code} | {s.name} (empty={s.consecutive_empty_scans}, connectors={','.join(s.connectors)})")

        print(f"Scuole in errore cronico (>=5 errori): {len(erroring)}")
        for s in erroring[:10]:
            print(f"  - {s.code} | {s.name} (err={s.consecutive_errors}, last={s.last_error[:80]})")

        return 0
    finally:
        db.close()


def _cmd_run(config_file: str | None) -> int:
    cfg = load_config(config_file)
    _setup_logging(cfg.log_level)
    db = Database(cfg.db_path)
    try:
        bot = InterpelliBot(cfg, db)
        bot.run_forever()
        return 0
    finally:
        db.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="autointerpelli",
        description="Monitor automatico interpelli scolastici (Torino città + Provincia di Trapani).",
    )
    parser.add_argument("--config", default=None, help="Percorso alternativo per config.yaml")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("discover", help="Scarica elenco scuole MIM e rileva albi/siti")

    scan_p = sub.add_parser("scan", help="Esegue una singola scansione")
    scan_p.add_argument("--dry-run", action="store_true", help="Non invia messaggi Telegram")
    scan_p.add_argument("--limit", type=int, default=None, help="Limita il numero di scuole (test)")

    sub.add_parser("run", help="Avvia il bot Telegram con scansioni periodiche")
    sub.add_parser("doctor", help="Mostra telemetria connettori, drift e scuole critiche")

    args = parser.parse_args(argv)
    if args.command == "discover":
        return _cmd_discover(args.config)
    if args.command == "scan":
        return _cmd_scan(args.config, dry_run=args.dry_run, limit=args.limit)
    if args.command == "run":
        return _cmd_run(args.config)
    if args.command == "doctor":
        return _cmd_doctor(args.config)
    return 1


if __name__ == "__main__":
    sys.exit(main())
