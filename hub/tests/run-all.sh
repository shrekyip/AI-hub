#!/bin/bash
# 跑全部测试。不需要任何口令和外网：Claude 和 Telegram 用本机的假接口顶替。
cd "$(dirname "$0")/../.." || exit 1
rc=0
for t in test_regression test_v14 test_fallback test_v143 test_v150 test_v151 test_v152 test_v153 test_v154 test_v155 test_v156 test_v157 test_v158 test_proposers test_update; do
  echo "=== $t"
  python3 "hub/tests/$t.py" | grep -v '^PASS' || true
  [ "${PIPESTATUS[0]}" -eq 0 ] || rc=1
done
exit $rc
