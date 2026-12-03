from collections import namedtuple
from datetime import datetime, timezone

from .operations import Operations
from .settings import configuration, default_sample, read
from .storage import CHANNELS, Database, Fault, integer, record, string
from .conservation_gate.contracts import Reader
from .conservation_gate.service import live_window, restrict
from .allotment.service import decide
from .atelier_terms.service import prepare
from .pickup_slip import service as receipts
from .pickup_slip.audit import owner_hash
from . import reservations
from .weave_lookup.service import shortlist
from .dye_observations.service import derive

Job = namedtuple('Job', 'raw identifier server_time data_time reader predecessor')


def editions_at(ledger, seconds):
    result = {}
    for stream in CHANNELS:
        active = ledger.edition(stream, at=seconds)
        if not active:
            raise Fault('NO_ACTIVE_EDITION', '业务初始化或生效时间有缺项', 409)
        result[stream] = active
    return result


def _index_for(edition, claimable):
    """Project the lexical postings onto the rolls that still have remainder."""
    postings = {}
    for token, entries in edition.get('postings', {}).items():
        postings[token] = {key: weight for key, weight in entries.items() if key in claimable}
    return dict(edition, postings=postings)


class SearchDesk:
    def __init__(self, db_path, clock=None):
        self.config = configuration()
        self.secured = self.config['confidential']
        self.repository = Database(db_path)
        self.manager = Operations(self.config)
        self.observe_clock = clock or self.server_clock

    @staticmethod
    def server_clock():
        return int(datetime.now(timezone.utc).timestamp())

    def seed(self, file=None):
        supplied = read(file or default_sample())
        with self.repository.transaction(write=True) as quest:
            return self.manager.seed(quest, supplied)

    def apply(self, action, body):
        with self.repository.transaction(write=True) as quest:
            return self.manager.apply(quest, action, body)

    def editions(self, channel=None):
        if channel is None:
            names = CHANNELS
        elif channel in CHANNELS:
            names = (channel,)
        else:
            raise Fault('UNKNOWN_CHANNEL', '无此业务登记册', 404)
        with self.repository.transaction(read=True) as quest:
            info = {}
            for name in names:
                info[name] = quest.chronology(name)
            return info

    def job(self, payload, owner):
        fields = record(payload)
        observed = self.observe_clock()
        given = integer(fields.get('at', observed), 'at')
        if given > observed:
            raise Fault('FUTURE_QUERY', '请求发生时间超前')
        previous = fields.get('prior')
        if previous is not None and not self.secured:
            raise Fault('UNSUPPORTED_CONTEXT', '当前接口没有对话引用')
        when = observed if self.secured else given
        return Job(fields, receipts.request_key(fields), observed, when, owner,
                   None if previous is None else string(previous, 'prior', 90))

    def binding(self, versions, second, reader):
        access = ''
        if self.secured:
            book = versions['catalog'].data
            rules = versions['policy'].data
            access = live_window(book['rows'], rules, reader, second)
        return receipts.Binding.for_editions(versions, window=access)

    def query(self, body, reader=Reader()):
        job = self.job(body, reader)
        with self.repository.transaction(write=True) as state:
            actual = editions_at(state, job.server_time)
            verified = self.binding(actual, job.server_time, reader)
            # 同一张单重试：沿用有效取料签，直接回放，不重复占料。
            replay = receipts.retry(state, job.identifier, job.raw, job.reader, verified)
            if replay is not None:
                replay['reservation'] = reservations.hold_summary(state, job.identifier)
                return self._decorate(state, replay)
            result = self.calculate(state, job, actual, verified)
            claim = result.pop('_claim', None)
            persisted = receipts.persist(state, job.identifier, job.raw, reader, verified, result, job.server_time)
            # 签发即占用：事务内按最新余量复核，并发超余量在此被拒绝。
            if claim is not None and claim.lines:
                reservations.reserve(state, job.identifier, owner_hash(reader), job.raw, claim, job.server_time)
            persisted['reservation'] = reservations.hold_summary(state, job.identifier)
            return self._decorate(state, persisted)

    def _decorate(self, ledger, body):
        """Attach the live remainder view; not part of the persisted receipt."""
        body['capacity_view'] = {key: cap.summary()
                                 for key, cap in reservations.capacities(ledger, reservations.live_rows(ledger)).items()}
        return body

    def calculate(self, state, job, actual, verified):
        versions = editions_at(state, job.data_time)
        versions['policy'] = actual['policy']
        previous, context_status = receipts.previous(state, job.predecessor, job.reader, verified)
        source = dict(job.raw, at=job.data_time)
        request = prepare(source, clock=job.server_time, dictionary=versions['dictionary'].data, settings=self.config,
                          prior=previous, prior_status=context_status)
        current = versions['catalog'].data
        protected = set(actual['catalog'].data['retired'])
        safe = {number: entry for number, entry in current['rows'].items() if number not in protected}
        # 召回与排位基于实时可领余量（含有效取料签占用，撤签/补录即时反映）。
        claimable, _caps = reservations.available_cards(safe, state)
        access = restrict(claimable, actual['policy'].data, request, job.reader, job.server_time, confidential=self.secured)
        recalled = shortlist(_index_for(current, claimable), access.valid, request, self.config)
        learned = derive(recalled.ordered, versions['signals'].data, request, self.config)
        selected = decide(recalled, request, learned, self.config, job.reader)
        result = receipts.payload(job.identifier, request, versions, verified, access, recalled, learned, selected, self.config)
        claim = reservations.plan_for(selected, request)
        result['_claim'] = claim
        result['scheduling'] = claim.summary() if claim is not None else {'request_id': request.request_id,
                                                                           'urgent': request.urgent,
                                                                           'complete': False, 'lines': []}
        return result

    def release_slip(self, identifier, reader=Reader()):
        timestamp = self.observe_clock()
        with self.repository.transaction(write=True) as state:
            editions_at(state, timestamp)
            return reservations.release(state, identifier, reader, timestamp)

    def receipt(self, identifier, reader=Reader()):
        timestamp = self.observe_clock()
        with self.repository.transaction(read=True) as state:
            known = editions_at(state, timestamp)
            validity = self.binding(known, timestamp, reader)
            content = receipts.readback(state, identifier, reader, validity)
            return self._decorate(state, content)
