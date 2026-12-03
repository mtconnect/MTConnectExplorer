
all: bin

bin: build
#	Build the client wheel and install it over the editable install so the
#	frozen binary uses (and proves) the real wheel
	rm -rf lib/dist
	venv/bin/python -m build --wheel lib
	venv/bin/pip install --force-reinstall lib/dist/*.whl
	venv/bin/pyinstaller installer.spec --clean

build: src/bin/agent venv/touchfile

clean:
	rm -rf build/
	rm -rf datasets/
	rm -rf dist/
	rm -rf src/bin/
	rm -rf test/
	rm -rf venv/

# Update venv when requirements.txt changes
venv/touchfile: requirements.txt
	echo "Setting up virtual environment..."
#	Create a virtual environment if it doesn't exist
	test -d venv || python3 -m venv venv
#	Install the dependencies (and the editable lib/) from requirements.txt
	venv/bin/pip install -Ur requirements.txt
#	Signal that venv has been updated due to a requirements.txt change
	touch venv/touchfile

# cppagent release bundled as src/bin/agent. Pinned rather than "latest": from 2.8.0.5 the
# Linux .deb needs GLIBCXX_3.4.34 (GCC 15 libstdc++), which Debian 13 and Ubuntu 24.04 lack,
# so the agent fails to start. Override with `make AGENT_VERSION=<x.y.z.w>` on a newer distro.
AGENT_VERSION ?= 2.8.0.4
AGENT_ARCH ?= $(subst aarch64,arm64,$(subst x86_64,amd64,$(shell uname -m)))
AGENT_DEB = mtconnect-agent_$(AGENT_VERSION)_$(AGENT_ARCH).deb

src/bin/agent:
#	Start from an empty temporary build directory
	rm -rf build && mkdir -p build
#	Download the .deb for this machine's architecture (-f: fail on HTTP errors)
	curl -fL -o build/agent.deb \
		https://github.com/mtconnect/cppagent/releases/download/v$(AGENT_VERSION)/$(AGENT_DEB)
#	Extract it. dpkg-deb handles any data.tar compression (gz, xz, zst; 2.8 uses zst);
#	without dpkg-deb, fall back to ar + tar (zst then needs the zstd tool installed)
	cd build && if command -v dpkg-deb >/dev/null; then dpkg-deb -x agent.deb .; \
		else ar x agent.deb && tar -xf data.tar.*; fi
	mkdir -p src/bin
	cp build/usr/bin/agent src/bin/
	rm -rf build/
#	Fail here, not mid-session, if this system's libraries can't run the agent
	src/bin/agent --version >/dev/null 2>&1 || { rm -f src/bin/agent; \
		echo "error: agent $(AGENT_VERSION) can't run here (missing libraries?); try another AGENT_VERSION" >&2; \
		exit 1; }
