from app.pipeline import cache


def make_conn(tmp_path):
    return cache.get_connection(tmp_path / "assessments.db")


def test_compute_cache_key_is_deterministic():
    key1 = cache.compute_cache_key("c1", "f1", "g1", "t1", "v1")
    key2 = cache.compute_cache_key("c1", "f1", "g1", "t1", "v1")
    assert key1 == key2


def test_compute_cache_key_changes_when_any_component_changes():
    base = cache.compute_cache_key("c1", "f1", "g1", "t1", "v1")
    assert cache.compute_cache_key("c2", "f1", "g1", "t1", "v1") != base
    assert cache.compute_cache_key("c1", "f2", "g1", "t1", "v1") != base
    assert cache.compute_cache_key("c1", "f1", "g2", "t1", "v1") != base
    assert cache.compute_cache_key("c1", "f1", "g1", "t2", "v1") != base
    assert cache.compute_cache_key("c1", "f1", "g1", "t1", "v2") != base
    assert cache.compute_cache_key("c1", "f1", "g1", "t1", "v1", prompt_hash="p1") != base
    assert cache.compute_cache_key("c1", "f1", "g1", "t1", "v1", routing_hash="r1") != base


def test_get_cached_assessment_returns_none_when_absent(tmp_path):
    conn = make_conn(tmp_path)
    assert cache.get_cached_assessment(conn, "nonexistent") is None


def test_save_and_get_round_trip(tmp_path):
    conn = make_conn(tmp_path)
    key = cache.compute_cache_key("c1", "f1", "g1", "t1", "v1")
    cache.save_assessment(conn, key, {"score": 0.9, "status": "eligible"}, "c1", "f1", "g1", "t1", "v1")
    result = cache.get_cached_assessment(conn, key)
    assert result == {"score": 0.9, "status": "eligible"}


def test_save_overwrites_the_same_key(tmp_path):
    conn = make_conn(tmp_path)
    key = cache.compute_cache_key("c1", "f1", "g1", "t1", "v1")
    cache.save_assessment(conn, key, {"score": 0.5}, "c1", "f1", "g1", "t1", "v1")
    cache.save_assessment(conn, key, {"score": 0.9}, "c1", "f1", "g1", "t1", "v1")
    result = cache.get_cached_assessment(conn, key)
    assert result == {"score": 0.9}


def test_persists_across_connections(tmp_path):
    db_path = tmp_path / "assessments.db"
    conn1 = cache.get_connection(db_path)
    key = cache.compute_cache_key("c1", "f1", "g1", "t1", "v1")
    cache.save_assessment(conn1, key, {"score": 0.9}, "c1", "f1", "g1", "t1", "v1")
    conn1.close()

    conn2 = cache.get_connection(db_path)
    assert cache.get_cached_assessment(conn2, key) == {"score": 0.9}
