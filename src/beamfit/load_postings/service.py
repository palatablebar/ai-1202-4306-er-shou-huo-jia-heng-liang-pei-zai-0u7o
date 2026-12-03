from collections import namedtuple
from threading import Lock

from .contracts import Hit, Retrieval, visible_listing
from .postings import Postings, domain_lane, rank_fuse
from ..primitives import Problem, fingerprint


# Structural twin of functools.CacheInfo so cache_status() keeps its old shape.
CacheInfo = namedtuple('CacheInfo', ('hits', 'misses', 'maxsize', 'currsize'))


class BrandWeightCache:
    """Brand-isolated posting and TF-IDF weight profiles.

    Each maker's profile is addressed by the fingerprint of that maker's own
    visible corpus.  Adding or removing stock for another maker changes neither
    the corpus digest nor the profile of the target maker, so its recall ranks
    and candidate list stay identical.  A catalog release or withdrawal that
    touches a maker drops only that maker's slot; the other brands' old weights
    remain cached and reusable.
    """

    def __init__(self, max_brands=64):
        self.maxsize = max_brands
        self._slots = {}
        self._lock = Lock()
        self.hits = 0
        self.misses = 0

    def get(self, maker, rows):
        digest = fingerprint(rows)
        with self._lock:
            slot = self._slots.get(maker)
            if slot is not None and slot[0] == digest:
                self.hits += 1
                return slot[1]
        index = Postings(rows)
        with self._lock:
            slot = self._slots.get(maker)
            if slot is not None and slot[0] == digest:
                self.hits += 1
                return slot[1]
            self.misses += 1
            self._slots[maker] = (digest, index)
            while len(self._slots) > self.maxsize:
                self._slots.pop(next(iter(self._slots)))
        return index

    def invalidate_brands(self, makers):
        with self._lock:
            for maker in makers or ():
                self._slots.pop(maker or '*', None)

    def invalidate_all(self):
        with self._lock:
            self._slots.clear()

    def makers(self):
        with self._lock:
            return tuple(sorted(self._slots))

    def info(self):
        with self._lock:
            return CacheInfo(self.hits, self.misses, self.maxsize, len(self._slots))


_weights = BrandWeightCache()


def invalidate_brands(makers):
    """Drop the cached weights of exactly the touched makers."""
    _weights.invalidate_brands(makers)


def invalidate_all_weights():
    _weights.invalidate_all()


def brand_weight_status():
    return {'cache': _weights.info()._asdict(), 'brands': _weights.makers()}


def _brand_scope(intent):
    maker = intent.facts.get('maker') if getattr(intent, 'facts', None) else None
    if isinstance(maker, str) and maker.strip():
        return maker
    return '*'


def retrieve(intent, edition, frame, live):
    if (intent.edition, intent.stamp) != (edition.number, edition.stamp) or live.edition != edition.number:
        raise Problem('RETRIEVAL_VERSION_CHANGED', status=409)
    visible = [row for name, row in sorted(edition.rows.items())
               if visible_listing(row, frame.actor, frame.at, live.states.get(name))]
    scope = _brand_scope(intent)
    if scope == '*':
        rows = visible
    else:
        # Recall is partitioned by the requested maker: other brands' stock can
        # neither enter the inverted set nor move the target brand's weights.
        rows = [row for row in visible if (row.get('fields') or {}).get('maker') == scope]
    if not intent.positive or not rows:
        return Retrieval(edition.number, edition.stamp, (), len(rows), {'lexical': 0, 'character': 0, 'domain': 0})
    postings = _weights.get(scope, rows)
    eligible = postings.eligible(intent.excluded)
    channels = {'lexical': postings.lexical(intent.positive, eligible),
                'character': postings.secondary(intent.positive, eligible)}
    recognized = set().union(*(lane.keys() for lane in channels.values()))
    channels['domain'] = domain_lane(postings, intent, recognized)
    pool = rank_fuse(channels, max(16, frame.size * 4))
    seen = sorted(pool, key=lambda name: (-pool[name][0], name))
    return Retrieval(edition.number, edition.stamp, tuple(
        Hit(postings.documents[name], pool[name][0], pool[name][1], postings.matched(name, intent.positive), edition.number)
        for name in seen), len(rows), {label: len(items) for label, items in channels.items()})


def cache_status():
    return _weights.info()
