import numpy as np

from common.normalization import build_zscore_scaler, normalize_zscore


def test_build_and_normalize_zscore():
    seq = np.array(
        [[[1.0, 10.0], [3.0, 14.0]], [[3.0, 14.0], [5.0, 18.0]]],
        dtype=np.float32,
    )
    exog = np.array([[2.0, 4.0], [4.0, 8.0]], dtype=np.float32)

    scaler = build_zscore_scaler(seq, exog)
    norm_seq, norm_exog = normalize_zscore(seq, exog, scaler)

    assert norm_seq.dtype == np.float32
    assert norm_exog.dtype == np.float32
    assert np.allclose(norm_seq.mean(axis=(0, 1)), [0.0, 0.0], atol=1e-6)
    assert np.allclose(norm_exog.mean(axis=0), [0.0, 0.0], atol=1e-6)

