"""The mask ends where the key ends, whatever text follows it.

jiangjiangshishi123 wrote this generator while reviewing #2742: a GitLab key of
two widths, four possible last characters and five suffixes, forty cases in
all, asserting that the key masks and everything around it survives. It is the
check that caught one word boundary after the whole alternation tightening the
GitLab shape, which has no end condition of its own, so a key against text in
a script without case was printed whole.

Every body is a repeated placeholder character; nothing here is a real
credential, and the configured secrets and proxy passwords are patched out so
the test reads only the token shapes.
"""

from itertools import product
from unittest.mock import patch

from freefall import redact as r


def test_localized_masks():
    tails = (")", " [test]", "。", "完成", "")
    with (
        patch.object(r, "configured_secrets", return_value=[]),
        patch.object(r, "proxy_passwords", return_value=[]),
    ):
        same = 0
        for width, last, tail in product((20, 27), "Q7_-", tails):
            dummy = "glpat-" + "Q" * (width - 1) + last
            same += r.redact("Demo (" + dummy + tail) == "Demo (" + r.MARK + tail
        assert same == 40, same
