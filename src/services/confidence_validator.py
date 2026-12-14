"""Score the initial analysis and any independent, matching HTTP replays."""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

from services.error_replicator import get_error_replicator
from utils.logger import setup_colored_logger
from utils.models import APIReplicationResult, DetectedError, ErrorReplicationSummary, RootCauseAnalysis

logger = setup_colored_logger('confidence_validator')
CONFIDENCE_THRESHOLD = 75.0


@dataclass
class ValidationIteration:
    iteration_number: int
    payload_variation: str
    replication_result: Optional[APIReplicationResult] = None
    analysis: Optional[RootCauseAnalysis] = None
    matches_initial: bool = False
    notes: str = ''


@dataclass
class ValidationResult:
    error_id: str
    initial_analysis: RootCauseAnalysis
    iterations: list[ValidationIteration] = field(default_factory=list)
    replication_summary: Optional[ErrorReplicationSummary] = None
    confidence_score: float = 0.0
    confidence_met: bool = False
    threshold: float = CONFIDENCE_THRESHOLD
    consistent_root_cause: str = ''
    divergent_findings: list[str] = field(default_factory=list)
    possible_causes: list[str] = field(default_factory=list)
    validated_at: datetime = field(default_factory=datetime.now)
    replay_failed: bool = False

    @property
    def total_iterations(self) -> int:
        return len(self.iterations)

    @property
    def matching_iterations(self) -> int:
        return sum(i.matches_initial for i in self.iterations)

    @property
    def evidence(self) -> str:
        if self.iterations:
            return f'{self.matching_iterations}/{self.total_iterations} replays matched the initial analysis.'
        if self.replay_failed:
            return 'Replay failed. No matching evidence was available.'
        return 'Replay skipped. Score based on the initial analysis only.'


class ConfidenceValidator:
    def __init__(self, ai_analyzer=None, confidence_threshold: float = CONFIDENCE_THRESHOLD):
        self._ai_analyzer = ai_analyzer
        self.confidence_threshold = confidence_threshold

    @property
    def ai_analyzer(self):
        if self._ai_analyzer is None:
            from services.ai_analyzer import get_ai_analyzer
            self._ai_analyzer = get_ai_analyzer()
        return self._ai_analyzer

    async def validate_error(
        self, error: DetectedError, initial_analysis: RootCauseAnalysis, base_url: Optional[str] = None,
    ) -> ValidationResult:
        result = ValidationResult(error.error_id, initial_analysis, threshold=self.confidence_threshold)
        replicator = get_error_replicator()
        if error.api_endpoint and not error.is_autocure_try and (base_url or replicator.base_url):
            try:
                result.replication_summary = await replicator.replicate_error(error, base_url)
                result.replay_failed = not result.replication_summary.results
            except Exception as exc:
                logger.warning('Replay failed: %s', exc)
                result.replay_failed = True

        if result.replication_summary:
            for number, attempt in enumerate(result.replication_summary.results, 1):
                item = ValidationIteration(number, attempt.request.variation_type, attempt)
                result.iterations.append(item)
                if not attempt.error_reproduced:
                    item.notes = attempt.error_message or f'HTTP {attempt.status_code} did not match the original error.'
                    continue
                replay = error.model_copy(update={
                    'error_id': f'{error.error_id}_iter{number}', 'message': attempt.error_message,
                    'original_payload': attempt.request.payload, 'payload': attempt.request.payload,
                    'is_autocure_try': True, 'raw_log': None, 'stack_trace': '',
                })
                try:
                    item.analysis = await self.ai_analyzer.analyze_error(error=replay, source_code=None, ast_context=None)
                    item.matches_initial = self._analyses_match(initial_analysis, item.analysis)
                    if not item.matches_initial:
                        item.notes = 'Reproduced the error, but the analysis differed.'
                        result.divergent_findings.append(item.analysis.root_cause)
                except Exception as exc:
                    logger.warning('Analysis failed for replay %s: %s', number, exc)
                    item.notes = 'Replay analysis failed.'

        # Skipping optional replay preserves the initial estimate. Failed attempts
        # remain in the denominator and cannot contribute matching evidence.
        score = initial_analysis.confidence * 100
        if result.iterations or result.replay_failed:
            score = 0.4 * score + 60 * result.matching_iterations / max(1, result.total_iterations)
        result.confidence_score = score
        result.confidence_met = score >= result.threshold
        if result.matching_iterations > result.total_iterations / 2:
            result.consistent_root_cause = initial_analysis.root_cause
        if not result.confidence_met:
            result.possible_causes = list(dict.fromkeys([initial_analysis.root_cause, *result.divergent_findings]))
        return result

    @staticmethod
    def _analyses_match(initial: RootCauseAnalysis, iteration: RootCauseAnalysis) -> bool:
        first = ' '.join(initial.root_cause.casefold().split())
        second = ' '.join(iteration.root_cause.casefold().split())
        return first not in ('', 'unable to determine root cause') and first == second

    def should_suggest_fixes(self, result: ValidationResult) -> bool:
        return result.confidence_met

    def get_summary_for_email(self, result: ValidationResult) -> dict:
        summary = {
            'confidence_score': result.confidence_score, 'confidence_met': result.confidence_met,
            'total_iterations': result.total_iterations, 'matching_iterations': result.matching_iterations,
            'message': result.evidence,
        }
        if result.confidence_met:
            summary.update(type='high_confidence', root_cause=result.initial_analysis.root_cause)
        else:
            summary.update(type='low_confidence', possible_causes=result.possible_causes,
                           divergent_findings=result.divergent_findings)
        return summary


_validator: Optional[ConfidenceValidator] = None


def get_confidence_validator() -> ConfidenceValidator:
    global _validator
    if _validator is None:
        _validator = ConfidenceValidator()
    return _validator
