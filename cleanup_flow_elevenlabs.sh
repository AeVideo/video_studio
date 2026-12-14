#!/usr/bin/env bash
# Запускать из ~/video_studio-experiment на машине oasis.
set -e

echo "1) Снапшот текущего состояния перед правками..."
git add -A && git commit -m "snapshot before Flow/ElevenLabs cleanup" --allow-empty
git checkout -b chore/cleanup-flow-elevenlabs

echo "2) Распаковываю изменённые файлы (main_window.py, screens.py, workers.py, verify_env.py, pyproject.toml, requirements-*.txt)..."
echo "   -> перед этим шагом скопируйте video_studio_modified_files.tar.gz в ~/video_studio-experiment"
tar -xzf video_studio_modified_files.tar.gz

echo "3) Удаляю модули Flow, ElevenLabs и неиспользуемый web/..."
git rm -r core/flow
git rm -r core/providers
git rm -r core/narration
git rm desktop/video_pipeline_gui/tabs/flow_tab.py
git rm desktop/video_pipeline_gui/tabs/flow_login_dialog.py
git rm scraping/flow_login_worker.py
git rm FLOW_INTEGRATION.md
git rm -r web

echo "4) Технический мусор (билд-артефакты, случайные файлы)..."
find . -name "__pycache__" -type d -exec rm -rf {} + 2>/dev/null || true
rm -rf video_studio.egg-info
rm -f _json
rmdir mobile 2>/dev/null || true

echo "5) Коммичу..."
git add -A
git commit -m "cleanup: remove Flow/Veo and ElevenLabs integration, unused web/, build artifacts

Flow (core/flow, core/providers, flow GUI tab/screen, scraping/flow_login_worker.py,
FLOW_INTEGRATION.md) and ElevenLabs narration (core/narration, ElevenLabsWorker) are
no longer part of the project direction. account_manager.py is kept — it also manages
plain API keys (Pexels/Pixabay/DeepSeek/DashScope), not just Flow accounts.
web/ (Gradio UI) had zero references anywhere in the codebase."

echo "Готово. Проверка запуска:"
echo "  python -c \"import desktop.video_pipeline_gui.main_window\""
