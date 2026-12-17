from __future__ import annotations

import argparse
import json
import sys
import time
from typing import Any

from emulibrary.core import bios as bios_core
from emulibrary.core import saves as saves_core
from emulibrary.core.configrender import apply_config, render_config
from emulibrary.core.context import AppContext
from emulibrary.core.detect import detect_emulator
from emulibrary.core.errors import EmuError
from emulibrary.core.installs import resolve_plan
from emulibrary.core.launch import build_launch_plan
from emulibrary.core.settings import Settings


def _print(data: Any) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False, default=str))


def _context(args) -> AppContext:
    settings = Settings.from_env()
    if getattr(args, "read_only", False):
        settings.read_only = True
    return AppContext(settings)


def _platform(context: AppContext, value: str):
    platform = context.catalog.find_platform(value)
    if not platform:
        raise EmuError("PLATFORM_NOT_FOUND", f"unknown platform '{value}'", http_status=404)
    return platform


def _emulator(context: AppContext, value: str):
    emulator = context.catalog.find_emulator(value)
    if not emulator:
        raise EmuError("EMULATOR_NOT_FOUND", f"unknown emulator '{value}'", http_status=404)
    return emulator


def cmd_doctor(args) -> int:
    context = _context(args)
    try:
        summary = context.system_summary(refresh=True)
        issues = context.catalog.validate()
        summary["catalog_health"] = {
            "healthy": not any(i["severity"] == "error" for i in issues),
            "errors": [i for i in issues if i["severity"] == "error"],
            "warnings": [i for i in issues if i["severity"] == "warning"],
        }
        _print(summary)
        return 0
    finally:
        context.close()


def cmd_platforms(args) -> int:
    context = _context(args)
    try:
        env = context.env()
        if args.platform:
            platform = _platform(context, args.platform)
            data = {
                "platform": platform.raw,
                "emulators": [
                    {
                        "id": emu.id,
                        "name": emu.name,
                        "installed": detect_emulator(context.catalog, emu, env).installed,
                    }
                    for emu in context.catalog.emulators_for_platform(platform.id)
                ],
            }
        else:
            data = {
                "platforms": [
                    {
                        "id": p.id,
                        "name": p.name,
                        "short_name": p.short_name,
                        "aliases": p.aliases,
                        "emulator_ids": p.emulator_ids,
                        "default_emulator": p.default_emulator,
                        "bios_group_ids": p.bios_group_ids,
                    }
                    for p in context.catalog.platforms.values()
                ]
            }
        _print(data)
        return 0
    finally:
        context.close()


def cmd_emulators(args) -> int:
    from emulibrary.core.detect import detect_emulator
    context = _context(args)
    try:
        env = context.env()
        if args.platform:
            platform = _platform(context, args.platform)
            emulators = context.catalog.emulators_for_platform(platform.id)
        else:
            emulators = list(context.catalog.emulators.values())
        items = []
        for emu in emulators:
            status = detect_emulator(context.catalog, emu, env)
            if args.installed is True and not status.installed:
                continue
            if args.installed is False and status.installed:
                continue
            items.append({
                "id": emu.id,
                "name": emu.name,
                "platforms": emu.platforms,
                "installed": status.installed,
                "install_state": status.install_state,
                "installs": status.installs,
                "emudeck": status.emudeck,
                "capabilities": emu.capabilities,
            })
        _print({"emulators": items, "count": len(items), "os": env.os.to_dict()})
        return 0
    finally:
        context.close()


def cmd_bios(args) -> int:
    context = _context(args)
    try:
        env = context.env()
        platform = _platform(context, args.platform)
        result = bios_core.scan_bios(context.catalog, platform.id, env, args.emulator)
        _print(result)
        return 0
    finally:
        context.close()


def cmd_saves(args) -> int:
    context = _context(args)
    try:
        env = context.env()
        platform = _platform(context, args.platform)
        kinds = {"save", "memory_card"}
        if args.states:
            kinds.add("state")
        result = saves_core.list_saves_for_platform(
            context.catalog, platform.id, env, emulator_id=args.emulator,
            kinds=kinds, checksum=args.checksum, include_locations=args.locations,
        )
        _print(result)
        return 0
    finally:
        context.close()


def cmd_configs(args) -> int:
    context = _context(args)
    try:
        result = context.configs.list_configs(
            emulator=args.emulator, os_value=args.os, device=args.device,
            status=args.status, q=args.q, include_non_public=args.include_pending,
            limit=args.limit,
        )
        _print(result)
        return 0
    finally:
        context.close()


def cmd_config(args) -> int:
    context = _context(args)
    try:
        env = context.env()
        config = context.configs.get_config(args.id_or_slug, include_non_public=args.include_pending)
        if args.apply:
            if not args.yes and not args.dry_run:
                _print({
                    "ok": False,
                    "status": {"code": "CONFIRMATION_REQUIRED", "message": "pass --yes to write files; use --dry-run to preview"},
                    "render": render_config(config, context.catalog, env, include_content=True),
                })
                return 2
            result = apply_config(
                config, context.catalog, env, dry_run=args.dry_run,
                backup=not args.no_backup, create_dirs=True, force=args.force,
            )
            _print(result)
        else:
            _print(render_config(config, context.catalog, env, include_content=True))
        return 0
    finally:
        context.close()


def cmd_cheevos(args) -> int:
    context = _context(args)
    try:
        cheevos = context.cheevos()
        if args.cheevos_command == "status":
            _print(cheevos.accounts())
            return 0
        if args.cheevos_command == "support":
            _print(cheevos.platform_support(args.emulator, args.platform, args.core or ""))
            return 0
        if args.cheevos_command == "login":
            token = args.token or ""
            if args.password:
                # Exchange the password once; only the login token is written.
                token = cheevos.connect(args.username, args.password)["token"]
            verify = not args.no_verify and not args.password
            if args.all:
                result = cheevos.login_all(
                    args.username, token, hardcore=(True if args.hardcore else None),
                    dry_run=args.dry_run, verify=verify,
                )
            else:
                if not args.emulator:
                    _print({"ok": False, "status": {"code": "EMULATOR_REQUIRED",
                                                    "message": "pass --emulator, or --all for every installed emulator"}})
                    return 2
                result = cheevos.login(
                    args.emulator, args.username, token,
                    hardcore=(True if args.hardcore else None),
                    dry_run=args.dry_run, verify=verify,
                )
            _print(result)
            return 0
        result = cheevos.logout(args.emulator, dry_run=args.dry_run)
        _print(result)
        return 0
    finally:
        context.close()


def cmd_install(args) -> int:
    context = _context(args)
    try:
        env = context.env(refresh=True)
        emulator = _emulator(context, args.emulator)
        plan = resolve_plan(context.catalog, emulator, env, method_id=args.method,
                            allow_sudo=args.allow_sudo)
        if not args.yes or args.dry_run:
            _print({
                "dry_run": True,
                "plan": plan.to_dict(),
                "hint": "pass --yes (and omit --dry-run) to execute",
            })
            return 0
        job = context.jobs.create(emulator, plan, env, dry_run=False,
                                  on_success=lambda _job: context.refresh())
        _print({"job": job})
        if job["state"] in {"queued", "running"}:
            last = None
            while True:
                current = context.jobs.get(job["id"]).to_dict()
                if current["state"] != last:
                    print(json.dumps({"state": current["state"], "phase": current["phase"], "progress": current["progress"]}), file=sys.stderr)
                    last = current["state"]
                if current["state"] in {"succeeded", "failed", "cancelled"}:
                    _print(current)
                    return 0 if current["state"] == "succeeded" else 1
                time.sleep(1)
        return 0 if job["state"] == "succeeded" else 1
    finally:
        context.close()


def cmd_jobs(args) -> int:
    context = _context(args)
    try:
        if args.job_id:
            _print(context.jobs.get(args.job_id).to_dict())
        else:
            _print(context.jobs.list(emulator=args.emulator, state=args.state, limit=args.limit))
        return 0
    finally:
        context.close()


def cmd_layout(args) -> int:
    context = _context(args)
    try:
        if args.action == "show":
            _print(context.layout())
            return 0
        payload: dict[str, Any] = {"preset": args.preset}
        for key in ("root", "roms_root", "bios_root", "saves_root", "states_root", "tools_root"):
            value = getattr(args, key, None)
            if value:
                payload[key] = value
        _print(context.set_layout(payload, create=args.create))
        return 0
    finally:
        context.close()


def cmd_launch(args) -> int:
    context = _context(args)
    try:
        result = build_launch_plan(
            context.catalog, context.env(), args.platform, args.emulator,
            args.rom, core=args.core, rom_uri=getattr(args, "rom_uri", None),
        )
        _print(result)
        return 0 if result.get("available") else 1
    finally:
        context.close()


def cmd_catalog(args) -> int:
    context = _context(args)
    try:
        if args.action == "check":
            issues = context.catalog.validate()
            _print({
                "summary": context.catalog.summary(),
                "errors": [i for i in issues if i["severity"] == "error"],
                "warnings": [i for i in issues if i["severity"] == "warning"],
                "healthy": not any(i["severity"] == "error" for i in issues),
            })
            return 0
        _print(context.catalog.to_dict())
        return 0
    finally:
        context.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="emulibrary", description="API-first emulator library manager")
    parser.add_argument("--read-only", action="store_true", help="refuse mutations")
    sub = parser.add_subparsers(dest="command", required=True)


    doctor = sub.add_parser("doctor", help="show OS, device, tools, paths, and catalog health")
    doctor.set_defaults(func=cmd_doctor)

    system = sub.add_parser("system", help="alias for doctor")
    system.set_defaults(func=cmd_doctor)

    platforms = sub.add_parser("platforms", help="list platforms")
    platforms.add_argument("--platform")
    platforms.set_defaults(func=cmd_platforms)

    emulators = sub.add_parser("emulators", help="list emulators and install state")
    emulators.add_argument("--platform")
    emulators.add_argument("--installed", action="store_true", default=None)
    emulators.add_argument("--not-installed", dest="installed", action="store_false")
    emulators.set_defaults(func=cmd_emulators)

    bios = sub.add_parser("bios", help="scan BIOS/system files")
    bios.add_argument("platform")
    bios.add_argument("--emulator")
    bios.set_defaults(func=cmd_bios)

    saves = sub.add_parser("saves", help="list saves for a platform")
    saves.add_argument("platform")
    saves.add_argument("--emulator")
    saves.add_argument("--states", action="store_true")
    saves.add_argument("--checksum", action="store_true")
    saves.add_argument("--locations", action="store_true")
    saves.set_defaults(func=cmd_saves)

    configs = sub.add_parser("configs", help="list named configurations")
    configs.add_argument("--emulator")
    configs.add_argument("--os")
    configs.add_argument("--device")
    configs.add_argument("--status")
    configs.add_argument("--q")
    configs.add_argument("--include-pending", action="store_true")
    configs.add_argument("--limit", type=int, default=50)
    configs.set_defaults(func=cmd_configs)

    config = sub.add_parser("config", help="render or apply a named configuration")
    config.add_argument("id_or_slug")
    config.add_argument("--apply", action="store_true")
    config.add_argument("--dry-run", action="store_true")
    config.add_argument("--yes", action="store_true")
    config.add_argument("--no-backup", action="store_true")
    config.add_argument("--force", action="store_true")
    config.add_argument("--include-pending", action="store_true")
    config.set_defaults(func=cmd_config)

    cheevos = sub.add_parser("cheevos", help="RetroAchievements sign-in for the installed emulators")
    cheevos_sub = cheevos.add_subparsers(dest="cheevos_command", required=True)
    cheevos_status = cheevos_sub.add_parser("status", help="which emulators hold an account, and as whom")
    cheevos_status.set_defaults(func=cmd_cheevos)
    cheevos_support = cheevos_sub.add_parser(
        "support", help="whether an emulator/core reports achievements for a platform")
    cheevos_support.add_argument("--emulator", required=True)
    cheevos_support.add_argument("--platform", required=True)
    cheevos_support.add_argument("--core", default="", help="RetroArch's libretro core name")
    cheevos_support.set_defaults(func=cmd_cheevos)
    cheevos_login = cheevos_sub.add_parser("login", help="write an account into one emulator or all of them")
    cheevos_login.add_argument("--username", required=True)
    credentials = cheevos_login.add_mutually_exclusive_group(required=True)
    credentials.add_argument("--password", help="account password, exchanged once for a login token")
    credentials.add_argument("--token", help="an existing Connect API login token")
    cheevos_login.add_argument("--emulator", help="one emulator id; omit with --all")
    cheevos_login.add_argument("--all", action="store_true", help="every installed emulator that supports it")
    cheevos_login.add_argument("--hardcore", action="store_true", help="also turn hardcore mode on")
    cheevos_login.add_argument("--no-verify", action="store_true",
                               help="write a token without checking it against retroachievements.org")
    cheevos_login.add_argument("--dry-run", action="store_true")
    cheevos_login.set_defaults(func=cmd_cheevos)
    cheevos_logout = cheevos_sub.add_parser("logout", help="clear one emulator's account")
    cheevos_logout.add_argument("--emulator", required=True)
    cheevos_logout.add_argument("--dry-run", action="store_true")
    cheevos_logout.set_defaults(func=cmd_cheevos)

    install = sub.add_parser("install", help="plan or run an emulator install")
    install.add_argument("emulator")
    install.add_argument("--method")
    install.add_argument("--allow-sudo", action="store_true")
    install.add_argument("--dry-run", action="store_true")
    install.add_argument("--yes", action="store_true")
    install.set_defaults(func=cmd_install)

    jobs = sub.add_parser("jobs", help="list or inspect install jobs")
    jobs.add_argument("job_id", nargs="?")
    jobs.add_argument("--emulator")
    jobs.add_argument("--state")
    jobs.add_argument("--limit", type=int, default=20)
    jobs.set_defaults(func=cmd_jobs)

    layout = sub.add_parser("layout", help="show or set the directory structure")
    layout.add_argument("action", nargs="?", default="show", choices=["show", "set"])
    layout.add_argument("--preset", default="auto", choices=["auto", "emudeck", "romm", "portable", "custom"])
    layout.add_argument("--root")
    layout.add_argument("--roms-root", dest="roms_root")
    layout.add_argument("--bios-root", dest="bios_root")
    layout.add_argument("--saves-root", dest="saves_root")
    layout.add_argument("--states-root", dest="states_root")
    layout.add_argument("--tools-root", dest="tools_root")
    layout.add_argument("--create", action="store_true")
    layout.set_defaults(func=cmd_layout)

    launch = sub.add_parser("launch", help="build a launch plan")
    launch.add_argument("--platform", required=True)
    launch.add_argument("--rom", required=True)
    launch.add_argument("--emulator")
    launch.add_argument("--core")
    launch.add_argument("--rom-uri", dest="rom_uri",
                        help="Android: the game's content:// URI, for emulators that open games through SAF")
    launch.set_defaults(func=cmd_launch)

    catalog = sub.add_parser("catalog", help="dump or validate the catalogue")
    catalog.add_argument("action", nargs="?", default="dump", choices=["dump", "check"])
    catalog.set_defaults(func=cmd_catalog)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except EmuError as exc:
        _print({"ok": False, "status": exc.status()})
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
