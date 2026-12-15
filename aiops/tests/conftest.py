import sys
from pathlib import Path

# Make aiops/ importable (canary_gate, common) whether pytest runs from aiops/ or /app.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
