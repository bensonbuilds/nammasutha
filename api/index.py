"""Vercel entry point for NammaSutha's secure data routes."""

from server import NammaSuthaHandler


class handler(NammaSuthaHandler):
    """Expose the existing API handler as a Vercel Python Function."""
