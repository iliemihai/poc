#!/bin/bash
# Slide Redesigner POC — Start Script
#
# Usage:
#   ./run.sh                    # Start the server
#   GEMINI_API_KEY=xxx ./run.sh # Start with Gemini API key for AI redesign
#
# Then open http://localhost:8899 in your browser

set -e

cd "$(dirname "$0")"

# Check dependencies
python3 -c "import fastapi, fitz, pptx, playwright" 2>/dev/null || {
    echo "Installing dependencies..."
    pip install -r requirements.txt
    python3 -m playwright install chromium
}

echo ""
echo "  ╔══════════════════════════════════════╗"
echo "  ║       Slide Redesigner POC           ║"
echo "  ╠══════════════════════════════════════╣"
echo "  ║  http://localhost:8899               ║"
echo "  ║                                      ║"
if [ -n "$GEMINI_API_KEY" ]; then
echo "  ║  Gemini API: CONNECTED               ║"
else
echo "  ║  Gemini API: NOT SET                 ║"
echo "  ║  Set GEMINI_API_KEY for AI redesign  ║"
fi
echo "  ╚══════════════════════════════════════╝"
echo ""

python3 -m uvicorn backend.main:app --host 0.0.0.0 --port 8899 --reload
