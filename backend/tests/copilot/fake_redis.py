"""Just enough Redis for the free-model brake tests: strings, sorted sets and WATCH / MULTI / EXEC."""
from redis.exceptions import WatchError


class FakeRedis:
    def __init__(self):
        self.kv, self.z, self.ver = {}, {}, {}
        self.on_get = None                     # hook run inside a pipeline's get(): lets a test interleave a writer

    def _bump(self, k):
        self.ver[k] = self.ver.get(k, 0) + 1

    def get(self, k):
        return self.kv.get(k)

    def set(self, k, v, **kw):
        self.kv[k] = v
        self._bump(k)
        return True

    def delete(self, k):
        self.kv.pop(k, None)
        self.z.pop(k, None)
        self._bump(k)

    def zadd(self, k, m):
        self.z.setdefault(k, {}).update(m)

    def zrangebyscore(self, k, lo, hi, withscores=False):
        rows = [(m, sc) for m, sc in self.z.get(k, {}).items() if sc >= lo]
        return rows if withscores else [m for m, _ in rows]

    def zremrangebyscore(self, k, lo, hi):
        self.z[k] = {m: sc for m, sc in self.z.get(k, {}).items() if not lo <= sc <= hi}

    def expire(self, *a):
        pass

    def pipeline(self):
        return _Pipe(self)


class _Pipe:
    def __init__(self, r):
        self.r, self.watched, self.queue, self.multi_on = r, {}, [], False

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def watch(self, k):
        self.watched[k] = self.r.ver.get(k, 0)

    def unwatch(self):
        self.watched = {}

    def get(self, k):
        v = self.r.kv.get(k)
        if self.r.on_get is not None:
            hook, self.r.on_get = self.r.on_get, None
            hook()
        return v

    def multi(self):
        self.multi_on = True

    def set(self, k, v, **kw):
        self.queue.append((k, v))

    def execute(self):
        for k, ver in self.watched.items():
            if self.r.ver.get(k, 0) != ver:
                raise WatchError("watched key changed")
        for k, v in self.queue:
            self.r.set(k, v)
        return [True] * len(self.queue)
