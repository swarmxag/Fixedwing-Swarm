from flockwave.server.ext.mavlink.link_quality import LinkQualityMeter


def feed(meter, seqs, start=100.0, rate=50.0):
    """Feeds the given sequence numbers at `rate` packets per second; returns
    the time of the last packet."""
    t = start
    for i, seq in enumerate(seqs):
        t = start + i / rate
        meter.add(seq, t)
    return t


def test_no_loss_is_100():
    meter = LinkQualityMeter()
    t = feed(meter, [i & 0xFF for i in range(200)])
    assert meter.percent(t) == 100


def test_every_tenth_packet_lost_is_90():
    meter = LinkQualityMeter()
    seqs = [i & 0xFF for i in range(250) if i % 10 != 5]
    t = feed(meter, seqs)
    # 225 received; 25 lost
    assert meter.percent(t) == 90


def test_wrap_from_255_to_0_is_not_loss():
    meter = LinkQualityMeter()
    t = feed(meter, [253, 254, 255, 0, 1, 2])
    assert meter.percent(t) == 100


def test_loss_across_wrap_is_counted():
    meter = LinkQualityMeter()
    t = feed(meter, [254, 255, 2])  # 0 and 1 lost
    assert meter.percent(t) == 60


def test_duplicates_are_ignored():
    meter = LinkQualityMeter()
    t = feed(meter, [1, 1, 2, 2, 3, 3, 4])
    assert meter.percent(t) == 100


def test_reordered_packet_is_ignored():
    meter = LinkQualityMeter()
    # 5 arrives late after 6: 5 was first counted as lost, the late copy is
    # ignored and does not reset the baseline
    t = feed(meter, [1, 2, 3, 4, 6, 5, 7, 8])
    assert meter.percent(t) == 88  # 7 received, 1 lost


def test_silence_longer_than_window_gives_none():
    meter = LinkQualityMeter()
    t = feed(meter, list(range(50)))
    assert meter.percent(t + 6) is None


def test_new_baseline_after_silence():
    meter = LinkQualityMeter()
    feed(meter, list(range(10)), start=100.0)
    # 3 s of silence, then the sequence continues far ahead: this must not be
    # counted as lost packets
    t = feed(meter, [150, 151, 152], start=103.0)
    assert meter.percent(t) == 100


def test_old_buckets_expire():
    meter = LinkQualityMeter()
    # one second with heavy loss ...
    feed(meter, [0, 50, 100], start=100.0, rate=10)
    # ... then 6 s of clean packets
    seqs = [(101 + i) & 0xFF for i in range(60)]
    t = feed(meter, seqs, start=101.0, rate=10)
    assert meter.percent(t) == 100
