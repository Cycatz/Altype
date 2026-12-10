"""altype: help at the text cursor.

Plugins import what they need from here:

    from altype import Plugin, Candidate, Info, Action, Status, Verdict, rules
"""

from . import rules
from .ai import AIBlocked, AIError, AIRequest, Cancelled
from .core import Altype
from .model import Action, Candidate, Edit, Info, Request, Status, Subject, Target, Verdict
from .plugin import Plugin

__version__ = "0.1.0"
__all__ = [
    "AIBlocked", "AIError", "AIRequest", "Action", "Candidate", "Cancelled", "Altype", "Edit",
    "Info", "Plugin", "Request", "Status", "Subject", "Target", "Verdict", "rules",
]
