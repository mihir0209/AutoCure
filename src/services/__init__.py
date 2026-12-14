"""
Services module for the Self-Healing Software System v2.0

Contains:
- log_analyzer: Parse and analyze incoming logs
- ast_service: AST building and analysis using tree-sitter
- github_service: GitHub/GitLab repository operations
- error_replicator: Replicate errors with payload variations
- ai_analyzer: AI-powered root cause analysis and code review
- email_service: Rich HTML email notifications
- report_store (via database.report_store): SQLite-backed HTML report index
"""

from .log_analyzer import LogAnalyzer
from .ast_service import ASTService, get_ast_service
from .github_service import GitHubService, get_github_service
from .error_replicator import ErrorReplicator, get_error_replicator
from .ai_analyzer import AIAnalyzer, get_ai_analyzer
try:
    from .autogen_analyzer import AutoGenAnalyzer, get_autogen_analyzer
except ImportError:
    AutoGenAnalyzer = None  # type: ignore
    get_autogen_analyzer = None  # type: ignore
from .email_service import EmailService, get_email_service
from .ast_trace_service import ASTTraceService, get_ast_trace_service
from .confidence_validator import ConfidenceValidator, get_confidence_validator


# Singleton instances (lazy initialization)
_log_analyzer = None


def get_log_analyzer() -> LogAnalyzer:
    global _log_analyzer
    if _log_analyzer is None:
        _log_analyzer = LogAnalyzer()
    return _log_analyzer


__all__ = [
    "LogAnalyzer",
    "ASTService",
    "GitHubService",
    "ErrorReplicator",
    "AIAnalyzer",
    "AutoGenAnalyzer",
    "EmailService",
    "ASTTraceService",
    "ConfidenceValidator",
    "get_log_analyzer",
    "get_ast_service",
    "get_github_service",
    "get_error_replicator",
    "get_ai_analyzer",
    "get_email_service",
    "get_ast_trace_service",
    "get_confidence_validator",
]
