"""Командная строка SpecLens AI.

    python -m speclens check docs/requirements.md -o reports/report.md
    python -m speclens check docs/requirements.md -o reports/report --format all
    python -m speclens serve
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from . import __version__
from .config import Settings
from .llm import REGISTRY
from .report import FORMATS, export, format_from_path

app = typer.Typer(add_completion=False, no_args_is_help=True, rich_markup_mode="rich",
                  help="SpecLens AI — агент статической проверки требований (ISO/IEC/IEEE 29148, IEEE 830).")
console = Console()

STAGE_ICON = {"ingest": "📄", "segment": "✂️ ", "rules": "📏", "requirements": "🔍", "set": "🧩", "verify": "✅",
              "verdict": "⚖️ ", "llm": "🤖", "done": "🏁"}


@app.command()
def check(
    document: Path = typer.Argument(..., help="Путь к документу с требованиями (PDF, DOCX, MD, TXT, HTML, XLSX, PPTX, RTF, изображение)"),
    output: Path = typer.Option(Path("reports/report.md"), "--output", "-o",
                                help="Путь к отчёту. Формат берётся из расширения (.md .html .pdf .docx .xlsx .json)"),
    fmt: Optional[str] = typer.Option(None, "--format", "-f",
                                      help=f"Форматы через запятую: {', '.join(FORMATS)} или all. Переопределяет расширение"),
    provider: Optional[str] = typer.Option(None, "--provider", "-p", help=f"Провайдер LLM: {', '.join(REGISTRY)} (по умолчанию из .env)"),
    model: Optional[str] = typer.Option(None, "--model", "-m", help="Модель (по умолчанию из .env)"),
    no_cache: bool = typer.Option(False, "--no-cache", help="Не использовать кэш ответов модели"),
    quiet: bool = typer.Option(False, "--quiet", "-q", help="Без вывода прогресса"),
):
    """Проверить документ и записать отчёт."""
    from .pipeline import Pipeline

    settings = Settings.load(provider, model)
    if no_cache:
        settings.cache = False

    if fmt:
        formats = list(FORMATS) if fmt.strip().lower() == "all" else [x.strip().lower() for x in fmt.split(",") if x.strip()]
        bad = [x for x in formats if x not in FORMATS]
        if bad:
            console.print(f"[red]Неизвестные форматы: {', '.join(bad)}. Доступны: {', '.join(FORMATS)}, all[/red]")
            raise typer.Exit(64)
    else:
        formats = [format_from_path(str(output)) or "md"]

    console.print(f"[bold]SpecLens AI[/bold] {__version__} · провайдер [cyan]{settings.provider}[/cyan] · модель [cyan]{settings.model}[/cyan]")

    def on_event(stage: str, msg: str, pct: float):
        if not quiet:
            prefix = f"[dim]{pct:5.0f}%[/dim] " if pct >= 0 else "       "
            console.print(f"{prefix}{STAGE_ICON.get(stage, '•')} {msg}")

    report = Pipeline(settings, on_event=on_event).run(str(document))
    results = export(report, output, formats)

    t = Table(title="Итог", show_header=False, box=None)
    t.add_row("Статус", report.status)
    if report.verdict:
        t.add_row("Вердикт", f"[bold]{report.verdict.label}[/bold]")
    t.add_row("Требований", str(len(report.requirements)))
    t.add_row("Дефектов", f"{len(report.findings)} (критичных {report.count('critical')}, серьёзных {report.count('major')}, "
                          f"незначительных {report.count('minor')})")
    t.add_row("Время", f"{report.passport.duration_sec} с, обращений к модели: {report.passport.llm_calls}")
    console.print(t)
    failed = False
    for f, path, err in results:
        if path:
            console.print(f"  📝 {f:12} → [green]{path}[/green]")
        else:
            failed = True
            console.print(f"  ⚠️  {f:12} → [red]{err}[/red]")

    # Коды выхода: 0 — проверено; 2 — документ не прочитан (отчёт с диагностикой записан); 3 — частичная проверка; 4 — отчёт не записан
    if failed and not any(p for _, p, _ in results):
        raise typer.Exit(4)
    if report.status == "unreadable":
        raise typer.Exit(2)
    if report.status == "partial":
        raise typer.Exit(3)


@app.command()
def serve(host: str = typer.Option("127.0.0.1", help="Адрес"), port: int = typer.Option(8000, help="Порт"),
          open_browser: bool = typer.Option(True, "--open/--no-open", help="Открыть браузер")):
    """Запустить веб-интерфейс."""
    import threading
    import webbrowser

    import uvicorn

    url = f"http://{host}:{port}"
    console.print(f"[bold]SpecLens AI[/bold] веб-интерфейс: [link={url}]{url}[/link]")
    if open_browser:
        threading.Timer(1.5, lambda: webbrowser.open(url)).start()
    uvicorn.run("speclens.web.app:app", host=host, port=port, log_level="warning")


@app.command()
def providers():
    """Показать доступные LLM-провайдеры и текущую настройку."""
    s = Settings.load()
    t = Table("Провайдер", "Модель по умолчанию", "Ключ")
    for name in REGISTRY:
        ss = Settings.load(name)
        t.add_row(("➤ " if name == s.provider else "  ") + name, ss.model, "задан" if ss.api_key else ("не нужен" if name == "ollama" else "—"))
    console.print(t)


def main():
    if sys.platform == "win32":
        try:
            sys.stdout.reconfigure(encoding="utf-8")
            sys.stderr.reconfigure(encoding="utf-8")
        except Exception:  # noqa: BLE001
            pass
    app()


if __name__ == "__main__":
    main()
