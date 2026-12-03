from collections import Counter, defaultdict
from math import log1p
import re
import unicodedata


UNIT = re.compile(r'[\u3400-\u9fff]+|[^\W_]+', re.UNICODE)


def searchable(value):
    return unicodedata.normalize('NFKC', value).casefold()


def fragments(value):
    bits = []
    for word in UNIT.findall(searchable(value)):
        bits.append(word)
        if all('\u3400' <= ch <= '\u9fff' for ch in word):
            bits.extend(word[i:i+2] for i in range(len(word) - 1))
    return bits


def character_pieces(value):
    """Character-level pieces for the auxiliary matching path.

    Two-character pitch tokens (``50``) and split code pieces (``lk-a1`` ->
    ``lk``/``a1``) are kept whole, and short code runs (``A12``) are split
    into adjacent bigrams.  Long latin prose tokens are deliberately not
    n-grammed: a nonsensical long query must stay evidence-free instead of
    colliding with common bigrams such as ``er``/``te``.
    """
    pieces = set()
    for word in UNIT.findall(searchable(value)):
        cjk = all('㐀' <= ch <= '鿿' for ch in word) if word else False
        if cjk:
            if len(word) == 2:
                pieces.add(word)
            for index in range(len(word) - 1):
                pieces.add(word[index:index + 2])
        else:
            if len(word) == 2:
                pieces.add(word)
            if len(word) <= 4:
                for index in range(len(word) - 1):
                    pieces.add(word[index:index + 2])
            if len(word) == 1 and word.isascii() and word.isalnum():
                pieces.add(word)
    return pieces


from math import sqrt


def sparse_counts(values):
    result = Counter()
    for contents, multiplier in values:
        for token in fragments(contents):
            result[token] += multiplier
    return result


def squared(vec):
    return sum(weight * weight for weight in vec.values())


class Postings:
    def __init__(self, rows):
        self.documents = {entry['key']:entry for entry in rows}
        self.display, self.tags, self.codes = {}, {}, {}
        counts = Counter()
        documents = {}
        for ref, entry in self.documents.items():
            fields = searchable(entry['label']), searchable(entry['body'])
            official = tuple(searchable(alias) for alias in entry['tags'])
            self.display[ref], self.tags[ref] = fields, official
            self.codes[ref] = self._code_surface(entry)
            vector = sparse_counts([(fields[0],5),(fields[1],1),*((value,3) for value in official)])
            documents[ref] = vector
            counts.update(vector.keys())
        self.idf = {piece:1+log1p(len(documents)/count) for piece,count in counts.items()}
        self.vectors = {}
        for reference, weights in documents.items():
            logarithmic = {word:(1+log1p(count))*self.idf[word] for word,count in weights.items()}
            norm = sqrt(squared(logarithmic))
            self.vectors[reference] = {word:value/norm for word,value in logarithmic.items()} if norm else {}

    @staticmethod
    def _code_surface(entry):
        """Structured, code-like surfaces carried outside label/body/tags.

        Pitch (step_mm), hole count, maker and the beam-pair/record code are
        exactly the short tokens a clerk types after filling the mounting
        specification; the character path matches against them.
        """
        spec = entry.get('fields') or {}
        raw_parts = (entry.get('key',''), spec.get('maker',''), spec.get('pairing',''),
                     spec.get('step_mm',''), spec.get('holes',''))
        return tuple(searchable(str(part)) for part in raw_parts if part != '' and part is not None)

    def lexical(self, text, eligible):
        concept = {part for phrase in text for part in fragments(phrase)} & self.idf.keys()
        if not concept:
            return {}
        vector = {word:self.idf[word] for word in concept}
        magnitude = sqrt(squared(vector))
        result = {}
        for key in eligible:
            indexed = self.vectors[key]
            aligned = sorted(concept & indexed.keys())
            if aligned:
                result[key] = sum(vector[word]*indexed[word] for word in aligned)/magnitude
        return result

    def eligible(self, negative):
        denied = {name for name, fields in self.display.items()
                  if any(any(term in field for field in (*fields, *self.tags[name])) for term in negative)}
        return self.documents.keys() - denied

    def matched(self, name, terms):
        title, detail = self.display[name]
        code_blob = ' '.join(self.codes[name])
        character_target = character_pieces(' '.join((title, *self.tags[name], *self.codes[name])))
        evidence = []
        for term in terms:
            normalized = searchable(term)
            if (term in title or term in detail or term in self.tags[name]
                    or normalized in code_blob
                    or (character_pieces(term) & character_target)):
                evidence.append(term)
        return tuple(evidence)

    def secondary(self, terms, eligible):
        requested = set().union(*(character_pieces(term) for term in terms))
        measure = {}
        for name in eligible:
            label, body = self.display[name]
            code_parts = self.codes[name]
            target = character_pieces(' '.join((label, *self.tags[name], *code_parts))) if requested else set()
            common = requested & target
            if common:
                measure[name] = len(common)/len(requested|target)
                continue
            if any(term in body for term in terms):
                measure[name] = 0.05
                continue
            # Bare pitch/short-code queries (including unit-suffixed forms)
            # match the structured code surface by character containment.
            code_blob = ' '.join(code_parts)
            if any(term and searchable(term) in code_blob for term in terms):
                measure[name] = 0.04
        return measure


def rank_fuse(channels, cap):
    ledger = defaultdict(list)
    for label, raw in channels.items():
        ranked = sorted((name for name in raw if raw[name] > 0), key=lambda name: (-raw[name], name))
        for rank, name in enumerate(ranked[:cap], 1):
            ledger[name].append((label, 1.0 / (28 + rank)))
    return {name: (sum(score for _, score in evidence), tuple(lane for lane, _ in evidence))
            for name, evidence in ledger.items()}


from decimal import Decimal


def accepted_dimensions(beam, mounting):
    return (beam['maker'], beam['step_mm'], beam['holes']) == mounting


def evaluate_load(record, reach, minimum):
    measured = record['fields']
    if measured['height_mm'] > reach or measured['condition'] < minimum:
        return None
    return Decimal(str(measured['rating_kg'])) * Decimal(measured['condition'])/100


def domain_lane(postings, intent, candidates):
    dimensions = tuple(intent.facts.get(field) for field in ('maker','step_mm','holes'))
    requested_load, slack, condition = [intent.facts.get(field) for field in ('load_kg','clearance_mm','min_condition')]
    if any(type(field) not in (float,int) for field in (requested_load,slack,condition)) or requested_load <= 0:
        return {}
    requirement = Decimal(str(requested_load))
    measured = {}
    for asset in candidates:
        rack = postings.documents[asset]
        if not accepted_dimensions(rack['fields'],dimensions):
            continue
        rating = evaluate_load(rack,slack,condition)
        if rating is None or rating < requirement:
            continue
        paint_clearance = slack - rack['fields']['height_mm']
        measured[asset] = float(rating / requirement) + min(paint_clearance, 100)/100
    return measured
