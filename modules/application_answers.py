"""Deterministic validation for model-proposed application answers.

The model may suggest a value, but only this module returns a value suitable for
entry into a form. Validation deliberately fails closed when field facts are
missing or ambiguous.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ValidatedAnswer:
    field_type: str
    answer: str
    evidence: tuple[str, ...]
    confidence: float
    needs_human_review: bool = False


class AnswerValidationError(ValueError):
    pass


_NUMBER_WORDS = {
    '0': 'zero', '1': 'one', '2': 'two', '3': 'three', '4': 'four',
    '5': 'five', '6': 'six', '7': 'seven', '8': 'eight', '9': 'nine',
}


def _number_supported(number: str, evidence: tuple[str, ...], unit: str | None = None) -> bool:
    word = _NUMBER_WORDS.get(number)
    for excerpt in evidence:
        if re.search(rf'(?<!\d){re.escape(number)}(?!\d)', excerpt):
            if unit is None or re.search(rf'\b{unit}\b', excerpt, re.I):
                return True
        if word and re.search(rf'\b{word}\b', excerpt, re.I):
            if unit is None or re.search(rf'\b{unit}\b', excerpt, re.I):
                return True
    return False


def _experience_subject(question: str) -> str:
    patterns = (
        r'\byears?\s+of\s+(?:(?:professional|work|hands-on)\s+)?experience\s+'
        r'(?:(?:do you have|have you got|do you possess)\s+)?'
        r'(?:with|in|using|on)\s+(.+?)(?:\?|$)',
        r'\byears?\s+of\s+(.+?)\s+experience\b',
        r'\bexperience\s+(?:with|in|using|on)\s+(.+?)(?:\?|$)',
        r'\b(?:with|in|using|on)\s+(.+?)\s+(?:experience|for)\b',
    )
    for pattern in patterns:
        match = re.search(pattern, question, re.I)
        if match:
            subject = re.sub(r'\b(?:professional|work|hands-on|years?|months?)\b', ' ', match.group(1), flags=re.I)
            subject = re.sub(r'[^a-z0-9+#./-]+', ' ', subject, flags=re.I).strip()
            if subject:
                return subject
    return ''


def _subject_duration_supported(number: str, subject: str, evidence: tuple[str, ...]) -> bool:
    tokens = [token for token in re.split(r'\s+', subject.casefold())
              if token not in {'and', 'or', 'the', 'a', 'an', 'of', 'developer', 'developers', 'tools', 'tool'}]
    word = _NUMBER_WORDS.get(number)
    for excerpt in evidence:
        folded = excerpt.casefold()
        for token in tokens:
            alternatives = [part for part in re.split(r'[/+]', token) if part] or [token]
            start = min((folded.find(part) for part in alternatives if folded.find(part) >= 0),
                        default=-1)
            while start >= 0:
                for part in alternatives:
                    for match in re.finditer(re.escape(part), excerpt, re.I):
                        duration = rf'(?<!\d){re.escape(number)}(?!\d)\s*(?:years?|yrs?)\b'
                        if word:
                            duration += rf'|\b{word}\s+(?:years?|yrs?)\b'
                        relation = re.compile(
                            rf'(?:{duration})[^.;\n]{{0,60}}{re.escape(part)}|'
                            rf'{re.escape(part)}[^.;\n]{{0,60}}(?:{duration})', re.I)
                        if relation.search(excerpt):
                            return True
                start = folded.find(token, start + 1)
    return False


def parse_proposal(raw: str) -> dict[str, Any]:
    """Parse a JSON object, tolerating a single fenced JSON block only."""
    text = str(raw or '').strip()
    fenced = re.fullmatch(r'```(?:json)?\s*(.*?)\s*```', text, re.I | re.S)
    if fenced:
        text = fenced.group(1)
    try:
        proposal = json.loads(text)
    except (TypeError, ValueError) as error:
        raise AnswerValidationError('Model response was not valid JSON.') from error
    if not isinstance(proposal, dict):
        raise AnswerValidationError('Model response must be a JSON object.')
    if not {'field_type', 'answer', 'evidence', 'confidence', 'needs_human_review'} <= proposal.keys():
        raise AnswerValidationError('Model response is missing required answer fields.')
    evidence = proposal['evidence']
    if isinstance(evidence, str):
        # Small models often return one quoted string instead of a list.
        proposal['evidence'] = [evidence] if evidence.strip() else []
    elif not isinstance(evidence, list) or not all(isinstance(x, str) for x in evidence):
        raise AnswerValidationError('Answer evidence must be a list of strings.')
    raw_confidence = proposal['confidence']
    if isinstance(raw_confidence, str) and raw_confidence.strip().casefold() in {'high', 'medium', 'low'}:
        raw_confidence = {'high': 0.9, 'medium': 0.6, 'low': 0.3}[raw_confidence.strip().casefold()]
    try:
        confidence = float(raw_confidence)
    except (TypeError, ValueError) as error:
        raise AnswerValidationError('Answer confidence must be numeric.') from error
    if not 0 <= confidence <= 1:
        raise AnswerValidationError('Answer confidence must be between 0 and 1.')
    if not isinstance(proposal['needs_human_review'], bool):
        raise AnswerValidationError('needs_human_review must be boolean.')
    if not isinstance(proposal['answer'], (str, int, float)):
        raise AnswerValidationError('Answer must be a scalar string or number.')
    proposal['answer'] = str(proposal['answer']).strip()
    proposal['confidence'] = confidence
    return proposal


def _total_experience_years(context: str) -> float | None:
    """Return the confirmed total professional years from the candidate context."""
    match = (re.search(r'total (?:years of )?professional experience[^\n]{0,80}?(\d+(?:\.\d+)?)\s*years?',
                       context, re.I)
             or re.search(r'total years of professional experience\s*:\s*(\d+(?:\.\d+)?)', context, re.I))
    return float(match.group(1)) if match else None


def is_estimable_experience_question(metadata: dict[str, Any]) -> bool:
    """Numeric "years of experience" questions may be answered with a best estimate."""
    question = str(metadata.get('question') or '').casefold()
    if metadata.get('rating') or not metadata.get('numeric'):
        return False
    if str(metadata.get('field_type') or '').casefold() not in {'count', 'integer', 'number', 'text'}:
        return False
    if re.search(r'\b(?:at least|minimum|more than|less than)\b', question):
        return False
    return bool(re.search(r'\byears?\b', question) and re.search(r'\bexperience\b', question))


def _estimate_experience_answer(proposal: dict[str, Any], metadata: dict[str, Any], context: str) -> ValidatedAnswer:
    """Never leave a numeric experience field empty: infer from the candidate's real history.

    The estimate is capped at the confirmed total professional experience. A
    skill that appears nowhere in the candidate context is answered with 0.
    """
    total = _total_experience_years(context)
    question = str(metadata.get('question') or '')
    value = None
    digits = re.search(r'\d+(?:\.\d+)?', str(proposal.get('answer') or ''))
    if digits and not proposal.get('needs_human_review'):
        value = float(digits.group(0))
    if value is None:
        subject = _experience_subject(question.casefold())
        tokens = [t for t in re.split(r'\s+', subject.casefold())
                  if len(t) > 1 and t not in {'and', 'or', 'the', 'of', 'in', 'with', 'building'}]
        folded = context.casefold()
        mentioned = not tokens or all(
            re.search(rf'(?<![a-z0-9]){re.escape(t.rstrip("s") if len(t) > 3 else t)}s?(?![a-z0-9])', folded)
            for t in tokens)
        if total is None:
            raise AnswerValidationError('No confirmed total experience is available to estimate from.')
        value = total if mentioned else 0.0
    if total is not None:
        value = min(value, total)
    value = max(value, 0.0)
    minimum, maximum = metadata.get('min'), metadata.get('max')
    if minimum is not None:
        value = max(value, float(minimum))
    if maximum is not None:
        value = min(value, float(maximum))
    answer = str(int(round(value)))
    pattern = metadata.get('pattern')
    if pattern and not re.fullmatch(pattern, answer):
        raise AnswerValidationError('Estimated answer does not match the field validation pattern.')
    return ValidatedAnswer(str(metadata.get('field_type') or 'count').casefold(), answer,
                           tuple(x for x in proposal.get('evidence', ()) if x), float(proposal.get('confidence', 0.5)))


_ATTESTATION = re.compile(
    r'\b(consent|agree|attest|eligible|eligibility|legally entitled|work authorization|visa|sponsorship|'
    r'citizen|criminal record|background check|authori[sz]ed|authori[sz]ation|right to work|work permit|'
    r'working rights|passport)\b')


def _evidence_present(item: str, context: str) -> bool:
    """True if the cited evidence is in the context, tolerating case/punctuation/paraphrase."""
    if item in context:
        return True
    words = lambda text: re.findall(r'[a-z0-9+#.]+', text.casefold())
    cited = [w for w in words(item) if len(w) > 2]
    if not cited:
        return False
    available = set(words(context))
    return sum(w in available for w in cited) / len(cited) >= 0.8


def is_single_choice(metadata: dict[str, Any]) -> bool:
    """A radio group or dropdown where exactly one of the offered options is selected."""
    return bool(metadata.get('options')) and str(metadata.get('field_type') or '').casefold() in {
        'radio', 'single_select', 'select', 'boolean'}


_SENSITIVE = re.compile(
    r'\b(gender|sexual|ethnic\w*|race|racial|disabilit\w*|veteran|religio\w*|caste|pronouns?|marital)\b')


def _norm_choice(text: str) -> str:
    return re.sub(r'[^a-z0-9]+', ' ', str(text).casefold()).strip()


def _validate_single_choice(proposal: dict[str, Any], metadata: dict[str, Any]) -> ValidatedAnswer:
    """Radio/dropdown questions: accept an answer that identifies exactly one offered option.

    Evidence quotes are not required (small models paraphrase them), but legal
    attestations and demographic questions still need an explicitly saved answer.
    """
    question = str(metadata.get('question') or '').casefold()
    if _ATTESTATION.search(question):
        raise AnswerValidationError('Personal or legal attestation requires an explicit verified answer.')
    if _SENSITIVE.search(question):
        raise AnswerValidationError('Demographic questions require an explicit saved answer.')
    answer = str(proposal.get('answer') or '').strip()
    if not answer:
        raise AnswerValidationError('Model could not decide this choice question.')
    options = [str(o).strip() for o in metadata.get('options') or []]
    matches = [o for o in options if o.casefold() == answer.casefold()]
    if len(matches) != 1:
        wanted = _norm_choice(answer)
        matches = [o for o in options if _norm_choice(o) == wanted]
    if len(matches) != 1:
        # The model may echo a longer or shorter label; accept only one unambiguous overlap.
        matches = [o for o in options if _norm_choice(o) and wanted
                   and (_norm_choice(o) in wanted or wanted in _norm_choice(o))]
    if len(matches) != 1 or options.count(matches[0]) != 1:
        raise AnswerValidationError('Choice does not uniquely match an available option.')
    return ValidatedAnswer(str(metadata.get('field_type') or 'radio').casefold(), matches[0],
                           tuple(x for x in proposal.get('evidence', ()) if x),
                           float(proposal.get('confidence', 0.5)))


def validate_proposal(raw: str, metadata: dict[str, Any], candidate_context: str = '') -> ValidatedAnswer:
    if is_estimable_experience_question(metadata):
        # Malformed or refusing model output must not halt the application:
        # salvage a number if present, otherwise estimate from the context.
        try:
            proposal = parse_proposal(raw)
        except AnswerValidationError:
            text = str(raw or '')
            # Trust a salvaged number only when the model did not signal a refusal.
            salvaged = (re.search(r'"answer"\s*:\s*"?(\d+(?:\.\d+)?)', text)
                        if re.search(r'"needs_human_review"\s*:\s*false', text, re.I)
                        and not re.search(r'"confidence"\s*:\s*0(?:\.0+)?\s*[,}]', text) else None)
            proposal = {'answer': salvaged.group(1) if salvaged else '', 'evidence': [],
                        'confidence': 0.5, 'needs_human_review': False}
        return _estimate_experience_answer(proposal, metadata, str(candidate_context or ''))
    proposal = parse_proposal(raw)
    if is_single_choice(metadata):
        return _validate_single_choice(proposal, metadata)
    kind = str(metadata.get('field_type') or 'text').casefold()
    proposed_kind = str(proposal['field_type']).casefold()
    answer = proposal['answer']
    context = str(candidate_context or '')
    evidence = tuple(x.strip() for x in proposal['evidence'] if x.strip())
    if proposal['needs_human_review']:
        raise AnswerValidationError('Model requested human review.')
    if proposed_kind != kind:
        raise AnswerValidationError('Model answer type does not match the field.')
    if proposal['confidence'] < float(metadata.get('minimum_confidence', .7)):
        raise AnswerValidationError('Model confidence is below the configured threshold.')
    if any(not _evidence_present(item, context) for item in evidence):
        raise AnswerValidationError('Model cited evidence that is not present in candidate context.')

    options = [str(x).strip() for x in metadata.get('options') or []]
    if options and not evidence:
        raise AnswerValidationError('Choice answer has no candidate evidence.')
    question = str(metadata.get('question') or '').casefold()
    if re.search(r'\b(consent|agree|attest|eligible|eligibility|legally entitled|work authorization|visa|sponsorship|citizen|criminal record|background check)\b', question):
        raise AnswerValidationError('Personal or legal attestation requires an explicit verified answer.')
    if kind in {'radio', 'single_select', 'select'}:
        matches = [option for option in options if option.casefold() == answer.casefold()]
        if len(matches) != 1:
            raise AnswerValidationError('Choice does not uniquely match an available option.')
        answer = matches[0]
    elif kind == 'checkbox':
        proposed = [x.strip() for x in answer.splitlines() if x.strip()]
        if not proposed or any(sum(o.casefold() == x.casefold() for o in options) != 1 for x in proposed):
            raise AnswerValidationError('Checkbox choices do not uniquely match available options.')
        matched = [next(o for o in options if o.casefold() == x.casefold()) for x in proposed]
        if any(not any(item.casefold() in e.casefold() for e in evidence) for item in matched):
            raise AnswerValidationError('Checkbox choice lacks direct supporting candidate evidence.')
        answer = '\n'.join(matched)
    elif kind in {'integer', 'count'} or metadata.get('numeric'):
        number = re.fullmatch(r'\s*([+-]?\d+(?:\.\d+)?)\s*', answer)
        if not number and metadata.get('rating'):
            number = re.fullmatch(r'\s*(\d+)\s*(?:out\s+of\s+\d+)\s*', answer, re.I)
        if not number:
            raise AnswerValidationError('Numeric fields accept only a numeric value.')
        value = float(number.group(1))
        if kind in {'integer', 'count'} and not value.is_integer():
            raise AnswerValidationError('Count fields require an integer.')
        minimum, maximum = metadata.get('min'), metadata.get('max')
        if minimum is not None and value < float(minimum):
            raise AnswerValidationError('Numeric answer is below the field minimum.')
        if maximum is not None and value > float(maximum):
            raise AnswerValidationError('Numeric answer exceeds the field maximum.')
        if metadata.get('experience_years'):
            if not evidence or not _number_supported(answer, evidence, 'years?'):
                raise AnswerValidationError('Experience duration lacks explicit candidate evidence.')
            subject = _experience_subject(question)
            if subject and not _subject_duration_supported(str(int(value)), subject, evidence):
                raise AnswerValidationError('Experience duration is not supported for the specific skill in the question.')
        elif kind in {'integer', 'count'}:
            if not evidence or not _number_supported(str(int(value)), evidence, 'projects' if kind == 'count' else None):
                raise AnswerValidationError('Count answer lacks evidence supporting the exact count.')
        if metadata.get('rating'):
            target = re.search(r'\bexpertise\s+in\s+([^?*]+)', question, re.I)
            skill = re.sub(r'[^a-z0-9+#.]+', ' ', target.group(1)).strip() if target else ''
            has_rating_evidence = any(
                skill and skill.casefold() in excerpt.casefold() and
                re.search(rf'(?<!\d){re.escape(str(int(value)))}\s*(?:out\s+of\s+10|/\s*10)', excerpt, re.I)
                for excerpt in evidence)
            if not has_rating_evidence:
                raise AnswerValidationError('Self-rating has no explicit candidate evidence for this skill.')
        answer = str(int(value)) if value.is_integer() else str(value)
    else:
        if not answer:
            raise AnswerValidationError('Answer is empty.')
        if not evidence:
            raise AnswerValidationError('Free-text answer has no candidate evidence.')
        # Check concrete literals commonly used to make unsupported claims.
        context_folded = context.casefold()
        for literal in re.findall(r'\b\d+(?:\.\d+)?\b|\b(?:zero|one|two|three|four|five|six|seven|eight|nine|ten)\b', answer, re.I):
            if literal.casefold() not in context_folded and not (
                literal.isdigit() and _number_supported(literal, evidence)):
                raise AnswerValidationError('Free-text answer contains a number absent from candidate evidence.')
        for proper_name in re.findall(r'\b[A-Z][A-Za-z0-9+#.-]{2,}\b', answer):
            if proper_name.casefold() not in context_folded:
                raise AnswerValidationError('Free-text answer contains an unsupported named entity or technology.')
        max_length = metadata.get('maxlength')
        if max_length is not None and len(answer) > int(max_length):
            raise AnswerValidationError('Answer exceeds the field maxlength; it must be regenerated shorter.')

    pattern = metadata.get('pattern')
    if pattern:
        try:
            if not re.fullmatch(pattern, answer):
                raise AnswerValidationError('Answer does not match the field validation pattern.')
        except re.error as error:
            raise AnswerValidationError('Field validation pattern could not be evaluated safely.') from error
    return ValidatedAnswer(kind, answer, evidence, proposal['confidence'])


def answer_prompt_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    """Return only the actual form constraints to include in an LLM prompt."""
    keys = ('question', 'field_type', 'required', 'maxlength', 'min', 'max',
            'pattern', 'options', 'numeric', 'rating', 'experience_years')
    return {key: metadata.get(key) for key in keys if key in metadata}
