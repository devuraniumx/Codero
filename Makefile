# Codero — Makefile shortcuts
.PHONY: install uninstall test demo

install:
	./install.sh

uninstall:
	pip3 uninstall -y codero || true
	rm -f ~/.local/bin/codero ~/.local/bin/Codero

test:
	python3 -m unittest discover -s tests -v

demo:
	./codero.sh --demo
