<div align="center">

# Spider Manager

### Take control of every download.

A desktop download manager built with Python and PyQt6. Queue files, keep transfers moving with segmented downloads, and manage everything from one clean interface.

[![Release](https://img.shields.io/github/v/release/zikani/spider_manager?style=for-the-badge)](https://github.com/zikani/spider_manager/releases/latest)
[![Stars](https://img.shields.io/github/stars/zikani/spider_manager?style=for-the-badge)](https://github.com/zikani/spider_manager/stargazers)
[![Issues](https://img.shields.io/github/issues/zikani/spider_manager?style=for-the-badge)](https://github.com/zikani/spider_manager/issues)
[![License](https://img.shields.io/github/license/zikani/spider_manager?style=for-the-badge)](LICENSE)

[Download for Windows](https://github.com/zikani/spider_manager/releases/latest) · [User guide](docs/USER_GUIDE.md) · [Report a bug](https://github.com/zikani/spider_manager/issues/new) · [Request a feature](https://github.com/zikani/spider_manager/issues/new)

</div>

> [!NOTE]
> Spider Manager is actively developed. Windows is the primary supported platform; Linux and macOS support is planned.

## Downloads at your pace

Spider Manager brings the controls you need to a single desktop app. Split supported downloads into parallel segments, pause and resume when plans change, and schedule transfers for a time that works for you.

- **Make the most of your connection.** Multi-segment downloading and configurable speed limits help you tune transfers to your network.
- **Keep your queue in reach.** Pause, resume, schedule, and organize downloads without juggling separate tools.
- **Capture links from your browser.** Chrome and Firefox extensions can send links straight to Spider Manager.
- **Bring media downloads into the same workflow.** yt-dlp integration supports video and audio sites, including YouTube and Vimeo.
- **Stay informed, not distracted.** Follow live progress, use system-tray controls, and choose sound notifications and a light or dark theme.
- **Make it yours.** An extensible plugin architecture supports additional download workflows.

## Supported platform

| Platform | Support | Architecture |
|:--|:--|:--|
| 🪟 **Windows** | Windows 10+ | `x86_64` |
| 🐧 **Linux** | Planned | `x86_64` / `arm64` |
| 🍎 **macOS** | Planned | `x86_64` / `arm64` |

> [!WARNING]
> Qt 6.6 and later requires the AVX instruction set. Older CPUs without AVX may not be supported.

## Get started

### Windows

1. Download the latest installer from [GitHub Releases](https://github.com/zikani/spider_manager/releases/latest).
2. Run the installer and follow the setup wizard.
3. Launch Spider Manager from the Start menu or desktop shortcut.

### Run from source

Requires Python 3.11 or later.

```bash
git clone https://github.com/zikani/spider_manager.git
cd spider_manager

# Optional, but recommended: create and activate a virtual environment
python -m venv .venv
# Windows
.venv\Scripts\activate
# macOS / Linux
source .venv/bin/activate

pip install -r requirements.txt
python main.py
```

## Browser extension

The browser extension can send links to the desktop app. For development setup instructions, see the [user guide](docs/USER_GUIDE.md#browser-extension-setup).

## Documentation

- [User guide](docs/USER_GUIDE.md) — installation, quick start, browser setup, and troubleshooting
- [API documentation](docs/API.md)
- [Build instructions](docs/BUILD.md)

## Roadmap

Planned improvements include download history and search, richer download organization, expanded statistics, cloud-storage integrations, and support for Linux and macOS. Check [open issues](https://github.com/zikani/spider_manager/issues) for current requests and known issues.

## Contributing

Ideas, bug reports, and pull requests are welcome. Please open an [issue](https://github.com/zikani/spider_manager/issues) to discuss a larger change before starting work.

1. Fork the repository.
2. Create a branch: `git checkout -b feature/your-change`.
3. Make and test your changes.
4. Open a pull request.

For code contributions, follow PEP 8, add type hints and docstrings to public functions, and include tests for new behavior.

## License

Spider Manager is distributed under the [MIT License](LICENSE).

## References

- [aiohttp](https://github.com/aio-libs/aiohttp) — asynchronous HTTP client/server
- [aioftp](https://github.com/aio-libs/aioftp) — asynchronous FTP client/server
- [libtorrent](https://github.com/arvidn/libtorrent) — BitTorrent implementation
- [PyQt6](https://github.com/PyQt6/PyQt6) — Python bindings for Qt
- [qasync](https://github.com/CabbageDevelopment/qasync) — asyncio event loop integration for Qt
- [yt-dlp](https://github.com/yt-dlp/yt-dlp) — video and audio downloader
- [FFmpeg](https://ffmpeg.org/) — audio and video toolkit
