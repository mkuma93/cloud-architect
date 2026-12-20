mkdir -p tests
cat > tests/test_example.py <<'EOF'
def test_example():
    assert 1 + 1 == 2
EOF

uv run pytest -v