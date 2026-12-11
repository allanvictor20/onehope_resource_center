"""
Entry point kept so Render's start command stays the same:
    uvicorn main:app --host 0.0.0.0 --port $PORT

The application itself lives in the app/ package — start with app/main.py.
"""

from app.main import app  # noqa: F401
