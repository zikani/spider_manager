"""
Spider Manager - Unified Setup Manager
Combines installer and uninstaller functionality in a single application.
Uses PyQt6 to create a professional setup wizard.
"""
import sys
import os
import shutil
import subprocess
from pathlib import Path
from PyQt6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QPushButton, QProgressBar, QTextEdit, QWizard,
    QWizardPage, QFileDialog, QRadioButton, QButtonGroup,
    QCheckBox, QMessageBox, QGridLayout, QGroupBox, QLineEdit
)
from PyQt6.QtCore import Qt, QThread, pyqtSignal, QTimer
from PyQt6.QtGui import QIcon, QFont


class InstallThread(QThread):
    progress_updated = pyqtSignal(int, str)
    install_complete = pyqtSignal(bool, str)
    log_message = pyqtSignal(str)

    def __init__(self, source_dir, install_dir, create_shortcuts, register_assoc):
        super().__init__()
        self.source_dir = source_dir
        self.install_dir = install_dir
        self.create_shortcuts = create_shortcuts
        self.register_assoc = register_assoc

    def run(self):
        try:
            self.log_message.emit(f"Starting installation to: {self.install_dir}")
            self.progress_updated.emit(5, "Preparing installation...")

            # Create installation directory
            self.install_dir.mkdir(parents=True, exist_ok=True)
            self.progress_updated.emit(10, "Creating directories...")

            # Copy files
            total_files = sum(1 for _ in self.source_dir.rglob('*') if _.is_file())
            copied_files = 0

            for item in self.source_dir.rglob('*'):
                if item.is_file():
                    relative_path = item.relative_to(self.source_dir)
                    dest_path = self.install_dir / relative_path
                    dest_path.parent.mkdir(parents=True, exist_ok=True)

                    shutil.copy2(item, dest_path)
                    copied_files += 1
                    progress = 10 + int((copied_files / total_files) * 70)
                    self.progress_updated.emit(progress, f"Copying {relative_path}...")
                    self.log_message.emit(f"Copied: {relative_path}")

            self.progress_updated.emit(85, "Creating shortcuts...")

            # Create shortcuts
            if self.create_shortcuts:
                self.create_desktop_shortcut()
                self.create_start_menu_shortcut()
                self.log_message.emit("Shortcuts created")

            # Copy setup manager for uninstall
            self.progress_updated.emit(88, "Copying setup manager...")
            setup_manager_source = Path(__file__).parent / "dist" / "setup_manager.exe"
            if setup_manager_source.exists():
                shutil.copy2(setup_manager_source, self.install_dir / "setup_manager.exe")
                self.log_message.emit("Setup manager copied for uninstall")
            else:
                self.log_message.emit("Warning: Setup manager not found - uninstall may not work")

            self.progress_updated.emit(90, "Registering file associations...")

            # Register file associations
            if self.register_assoc:
                self.register_file_associations()
                self.log_message.emit("File associations registered")

            self.progress_updated.emit(95, "Writing uninstall information...")

            # Write uninstall info
            self.write_uninstall_info()
            self.log_message.emit("Uninstall information written")

            self.progress_updated.emit(100, "Installation complete!")
            self.install_complete.emit(True, "Installation completed successfully!")

        except Exception as e:
            self.log_message.emit(f"Error: {str(e)}")
            self.install_complete.emit(False, str(e))

    def create_desktop_shortcut(self):
        """Create desktop shortcut."""
        desktop = Path.home() / "Desktop"
        target = self.install_dir / "SpiderManager.exe"
        shortcut = desktop / "Spider Manager.lnk"

        try:
            ps_script = f'''
            $WshShell = New-Object -ComObject WScript.Shell
            $Shortcut = $WshShell.CreateShortcut("{shortcut}")
            $Shortcut.TargetPath = "{target}"
            $Shortcut.WorkingDirectory = "{self.install_dir}"
            $Shortcut.Description = "Spider Manager - Professional Download Manager"
            $Shortcut.Save()
            '''
            result = subprocess.run(
                ["powershell", "-Command", ps_script],
                check=True,
                capture_output=True,
                text=True,
                shell=True
            )
            if result.stderr:
                self.log_message.emit(f"PowerShell stderr: {result.stderr}")
        except subprocess.CalledProcessError as e:
            self.log_message.emit(f"Warning: Could not create desktop shortcut: {e}")
            self.log_message.emit(f"Error output: {e.stderr}")
        except Exception as e:
            self.log_message.emit(f"Warning: Could not create desktop shortcut: {e}")

    def create_start_menu_shortcut(self):
        """Create Start Menu shortcut."""
        start_menu = Path(os.environ.get('APPDATA', '')) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
        spider_dir = start_menu / "Spider Manager"
        spider_dir.mkdir(parents=True, exist_ok=True)

        target = self.install_dir / "SpiderManager.exe"
        shortcut = spider_dir / "Spider Manager.lnk"

        try:
            ps_script = f'''
            $WshShell = New-Object -ComObject WScript.Shell
            $Shortcut = $WshShell.CreateShortcut("{shortcut}")
            $Shortcut.TargetPath = "{target}"
            $Shortcut.WorkingDirectory = "{self.install_dir}"
            $Shortcut.Description = "Spider Manager - Professional Download Manager"
            $Shortcut.Save()
            '''
            result = subprocess.run(
                ["powershell", "-Command", ps_script],
                check=True,
                capture_output=True,
                text=True,
                shell=True
            )
            if result.stderr:
                self.log_message.emit(f"PowerShell stderr: {result.stderr}")
        except subprocess.CalledProcessError as e:
            self.log_message.emit(f"Warning: Could not create Start Menu shortcut: {e}")
            self.log_message.emit(f"Error output: {e.stderr}")
        except Exception as e:
            self.log_message.emit(f"Warning: Could not create Start Menu shortcut: {e}")

    def register_file_associations(self):
        """Register .spider file association."""
        try:
            import winreg
            exe_path = str(self.install_dir / "SpiderManager.exe")

            # Create file association
            with winreg.CreateKey(winreg.HKEY_CLASSES_ROOT, ".spider") as key:
                winreg.SetValue(key, None, winreg.REG_SZ, "SpiderManager.Download")

            with winreg.CreateKey(winreg.HKEY_CLASSES_ROOT, "SpiderManager.Download") as key:
                winreg.SetValue(key, None, winreg.REG_SZ, "Spider Manager Download")
                winreg.SetValue(key, "DefaultIcon", winreg.REG_SZ, f"{exe_path},0")

            with winreg.CreateKey(winreg.HKEY_CLASSES_ROOT, "SpiderManager.Download\\shell\\open\\command") as key:
                winreg.SetValue(key, None, winreg.REG_SZ, f'"{exe_path}" "%1"')

        except Exception as e:
            self.log_message.emit(f"Warning: Could not register file associations: {e}")

    def write_uninstall_info(self):
        """Write uninstall information to registry for Programs and Features."""
        try:
            import winreg
            exe_path = str(self.install_dir / "SpiderManager.exe")
            setup_exe = str(self.install_dir / "setup_manager.exe")

            # Write to HKLM for Programs and Features
            with winreg.CreateKey(winreg.HKEY_LOCAL_MACHINE, "Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\SpiderManager") as key:
                winreg.SetValue(key, "DisplayName", winreg.REG_SZ, "Spider Manager")
                winreg.SetValue(key, "DisplayVersion", winreg.REG_SZ, "1.1.0")
                winreg.SetValue(key, "Publisher", winreg.REG_SZ, "Spider Manager Team")
                winreg.SetValue(key, "InstallLocation", winreg.REG_SZ, str(self.install_dir))
                winreg.SetValue(key, "UninstallString", winreg.REG_SZ, f'"{setup_exe}" --uninstall')
                winreg.SetValue(key, "DisplayIcon", winreg.REG_SZ, f'{exe_path},0')
                winreg.SetValue(key, "NoModify", winreg.REG_DWORD, 1)
                winreg.SetValue(key, "NoRepair", winreg.REG_DWORD, 1)
                winreg.SetValueEx(key, "EstimatedSize", 0, winreg.REG_DWORD, 200000)

            # Also write to our own registry key
            with winreg.CreateKey(winreg.HKEY_LOCAL_MACHINE, "Software\\SpiderManager") as key:
                winreg.SetValue(key, "InstallLocation", winreg.REG_SZ, str(self.install_dir))
                winreg.SetValue(key, "Version", winreg.REG_SZ, "1.1.0")
                winreg.SetValue(key, "Publisher", winreg.REG_SZ, "Spider Manager Team")

            self.log_message.emit("Uninstall information written to registry")
        except PermissionError as e:
            self.log_message.emit(f"Warning: Could not write to HKLM (admin rights required): {e}")
            # Try HKCU as fallback
            try:
                with winreg.CreateKey(winreg.HKEY_CURRENT_USER, "Software\\SpiderManager") as key:
                    winreg.SetValue(key, "InstallLocation", winreg.REG_SZ, str(self.install_dir))
                    winreg.SetValue(key, "Version", winreg.REG_SZ, "1.1.0")
                self.log_message.emit("Install info written to HKCU instead")
            except Exception as e2:
                self.log_message.emit(f"Warning: Could not write install info: {e2}")
        except Exception as e:
            self.log_message.emit(f"Warning: Could not write uninstall info: {e}")


class UninstallThread(QThread):
    progress_updated = pyqtSignal(int, str)
    uninstall_complete = pyqtSignal(bool, str)

    def __init__(self, install_dir, remove_shortcuts, remove_registry, remove_userdata):
        super().__init__()
        self.install_dir = install_dir
        self.remove_shortcuts = remove_shortcuts
        self.remove_registry = remove_registry
        self.remove_userdata = remove_userdata

    def run(self):
        try:
            self.progress_updated.emit(10, "Stopping application...")

            # Try to stop running instances
            try:
                import psutil
                for proc in psutil.process_iter(['pid', 'name']):
                    if proc.info['name'] == 'SpiderManager.exe':
                        proc.kill()
                        self.progress_updated.emit(15, "Stopped running instance")
            except ImportError:
                pass
            except Exception as e:
                pass

            self.progress_updated.emit(20, "Removing shortcuts...")

            # Remove desktop shortcut
            if self.remove_shortcuts:
                desktop = Path.home() / "Desktop"
                shortcut = desktop / "Spider Manager.lnk"
                if shortcut.exists():
                    shortcut.unlink()
                    self.progress_updated.emit(30, "Desktop shortcut removed")

                # Remove Start Menu shortcuts
                start_menu = Path(os.environ.get('APPDATA', '')) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
                spider_dir = start_menu / "Spider Manager"
                if spider_dir.exists():
                    shutil.rmtree(spider_dir)
                    self.progress_updated.emit(40, "Start Menu shortcuts removed")

            self.progress_updated.emit(50, "Removing registry entries...")

            # Remove registry entries
            if self.remove_registry:
                try:
                    import winreg

                    # Remove from Programs and Features
                    try:
                        winreg.DeleteKey(winreg.HKEY_LOCAL_MACHINE, "Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\SpiderManager")
                    except FileNotFoundError:
                        pass

                    # Remove our registry key
                    try:
                        winreg.DeleteKey(winreg.HKEY_LOCAL_MACHINE, "Software\\SpiderManager")
                    except FileNotFoundError:
                        pass

                    # Remove file associations
                    try:
                        winreg.DeleteKey(winreg.HKEY_CLASSES_ROOT, "SpiderManager.Download\\shell\\open\\command")
                        winreg.DeleteKey(winreg.HKEY_CLASSES_ROOT, "SpiderManager.Download\\shell\\open")
                        winreg.DeleteKey(winreg.HKEY_CLASSES_ROOT, "SpiderManager.Download")
                        winreg.DeleteKey(winreg.HKEY_CLASSES_ROOT, ".spider")
                    except FileNotFoundError:
                        pass

                    self.progress_updated.emit(70, "Registry entries removed")
                except Exception as e:
                    self.progress_updated.emit(70, f"Warning: Could not remove all registry entries: {e}")

            self.progress_updated.emit(80, "Removing installation files...")

            # Remove installation directory
            if self.install_dir.exists():
                shutil.rmtree(self.install_dir)
                self.progress_updated.emit(90, "Installation files removed")

            self.progress_updated.emit(95, "Cleaning user data...")

            # Optionally remove user data
            if self.remove_userdata:
                user_data = Path.home() / ".spider_manager"
                if user_data.exists():
                    shutil.rmtree(user_data)
                    self.progress_updated.emit(96, "User data removed")

            self.progress_updated.emit(100, "Uninstallation complete!")
            self.uninstall_complete.emit(True, "Uninstallation completed successfully!")

        except Exception as e:
            self.uninstall_complete.emit(False, str(e))


# ============ Mode Selection Page ============

class ModeSelectionPage(QWizardPage):
    def __init__(self):
        super().__init__()
        self.setTitle("Setup Mode")
        self.setSubTitle("Choose whether to install or uninstall Spider Manager.")

        layout = QVBoxLayout()

        label = QLabel(
            "Spider Manager Setup Manager\n\n"
            "Please select the operation you want to perform:"
        )
        label.setWordWrap(True)
        layout.addWidget(label)

        group = QGroupBox("Select Operation")
        group_layout = QVBoxLayout()

        self.radio_install = QRadioButton("Install Spider Manager")
        self.radio_install.setChecked(True)
        self.radio_uninstall = QRadioButton("Uninstall Spider Manager")

        group_layout.addWidget(self.radio_install)
        group_layout.addWidget(self.radio_uninstall)
        group.setLayout(group_layout)
        layout.addWidget(group)

        self.setLayout(layout)

    def get_mode(self):
        return 'install' if self.radio_install.isChecked() else 'uninstall'


# ============ Install Pages ============

class InstallWelcomePage(QWizardPage):
    def __init__(self):
        super().__init__()
        self.setTitle("Welcome to Spider Manager Setup")
        self.setSubTitle("This wizard will install Spider Manager on your computer.")

        layout = QVBoxLayout()

        label = QLabel(
            "Spider Manager is a professional download manager built with Python and PyQt6.\n\n"
            "Features:\n"
            "• Multi-segment downloading for faster speeds\n"
            "• Browser integration (Chrome/Firefox)\n"
            "• Video/audio support (YouTube, Vimeo, etc.)\n"
            "• FTP/FTPS and BitTorrent support\n"
            "• Scheduling and speed limiting\n\n"
            "Click Next to continue."
        )
        label.setWordWrap(True)
        layout.addWidget(label)
        self.setLayout(layout)


class LicensePage(QWizardPage):
    def __init__(self):
        super().__init__()
        self.setTitle("License Agreement")
        self.setSubTitle("Please read the license agreement.")

        layout = QVBoxLayout()

        license_text = QTextEdit()
        license_text.setReadOnly(True)
        license_text.setText(
            "MIT License\n\n"
            "Copyright (c) 2024-2026 Spider Manager Team\n\n"
            "Permission is hereby granted, free of charge, to any person obtaining a copy\n"
            "of this software and associated documentation files (the \"Software\"), to deal\n"
            "in the Software without restriction, including without limitation the rights\n"
            "to use, copy, modify, merge, publish, distribute, sublicense, and/or sell\n"
            "copies of the Software, and to permit persons to whom the Software is\n"
            "furnished to do so, subject to the following conditions:\n\n"
            "The above copyright notice and this permission notice shall be included in all\n"
            "copies or substantial portions of the Software.\n\n"
            "THE SOFTWARE IS PROVIDED \"AS IS\", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR\n"
            "IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,\n"
            "FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE\n"
            "AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER\n"
            "LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,\n"
            "OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE\n"
            "SOFTWARE."
        )
        layout.addWidget(license_text)

        self.agree_checkbox = QCheckBox("I accept the license agreement")
        self.agree_checkbox.toggled.connect(self.completeChanged)
        layout.addWidget(self.agree_checkbox)

        self.registerField("licenseAccepted*", self.agree_checkbox)
        self.setLayout(layout)

    def isComplete(self):
        return self.agree_checkbox.isChecked()


class InstallLocationPage(QWizardPage):
    def __init__(self):
        super().__init__()
        self.setTitle("Choose Install Location")
        self.setSubTitle("Select the folder where you want to install Spider Manager.")

        layout = QVBoxLayout()

        default_path = Path("C:/Program Files/Spider Manager")

        # Radio buttons for predefined locations
        group = QGroupBox("Quick Select")
        group_layout = QVBoxLayout()

        self.radio_program_files = QRadioButton(f"Program Files ({default_path})")
        self.radio_program_files.setChecked(True)
        self.radio_local_app = QRadioButton("Local AppData")
        self.radio_custom = QRadioButton("Custom location")

        group_layout.addWidget(self.radio_program_files)
        group_layout.addWidget(self.radio_local_app)
        group_layout.addWidget(self.radio_custom)
        group.setLayout(group_layout)
        layout.addWidget(group)

        # Custom path input
        self.path_input = QLineEdit(str(default_path))
        self.path_input.textChanged.connect(self.completeChanged)
        layout.addWidget(QLabel("Installation path:"))
        layout.addWidget(self.path_input)

        # Browse button
        browse_layout = QHBoxLayout()
        browse_btn = QPushButton("Browse...")
        browse_btn.clicked.connect(self.browse)
        browse_layout.addWidget(browse_btn)
        browse_layout.addStretch()
        layout.addLayout(browse_layout)

        # Connect radio buttons
        self.radio_program_files.toggled.connect(lambda: self.set_path(str(default_path)))
        self.radio_local_app.toggled.connect(lambda: self.set_path(str(Path.home() / "AppData" / "Local" / "Spider Manager")))
        self.radio_custom.toggled.connect(lambda: self.path_input.setFocus())

        self.registerField("installPath*", self.path_input)
        self.setLayout(layout)

    def set_path(self, path):
        self.path_input.setText(path)

    def browse(self):
        folder = QFileDialog.getExistingDirectory(self, "Select Installation Folder")
        if folder:
            self.path_input.setText(folder)
            self.radio_custom.setChecked(True)

    def isComplete(self):
        return bool(self.path_input.text().strip())


class InstallOptionsPage(QWizardPage):
    def __init__(self):
        super().__init__()
        self.setTitle("Choose Options")
        self.setSubTitle("Select additional installation options.")

        layout = QVBoxLayout()

        self.create_shortcuts = QCheckBox("Create desktop and Start Menu shortcuts")
        self.create_shortcuts.setChecked(True)
        layout.addWidget(self.create_shortcuts)

        self.register_assoc = QCheckBox("Register .spider file association")
        self.register_assoc.setChecked(True)
        layout.addWidget(self.register_assoc)

        self.registerField("createShortcuts", self.create_shortcuts)
        self.registerField("registerAssoc", self.register_assoc)
        self.setLayout(layout)


class InstallPage(QWizardPage):
    def __init__(self, source_dir):
        super().__init__()
        self.source_dir = source_dir
        self.setTitle("Installing")
        self.setSubTitle("Please wait while Spider Manager is being installed.")

        layout = QVBoxLayout()

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        layout.addWidget(self.progress_bar)

        self.status_label = QLabel("Preparing...")
        layout.addWidget(self.status_label)

        self.log_text = QTextEdit()
        self.log_text.setReadOnly(True)
        self.log_text.setMaximumHeight(150)
        layout.addWidget(self.log_text)

        self.setLayout(layout)
        self.install_thread = None

    def initializePage(self):
        if not self.source_dir:
            QMessageBox.critical(self, "Error", "Source directory not found. Cannot install.")
            self.wizard().back()
            return

        install_path = Path(self.field("installPath"))
        create_shortcuts = self.field("createShortcuts")
        register_assoc = self.field("registerAssoc")

        self.install_thread = InstallThread(
            self.source_dir,
            install_path,
            create_shortcuts,
            register_assoc
        )
        self.install_thread.progress_updated.connect(self.update_progress)
        self.install_thread.install_complete.connect(self.install_finished)
        self.install_thread.log_message.connect(self.add_log)
        self.install_thread.start()

    def update_progress(self, value, message):
        self.progress_bar.setValue(value)
        self.status_label.setText(message)

    def add_log(self, message):
        self.log_text.append(message)

    def install_finished(self, success, message):
        if success:
            self.wizard().button(QWizard.WizardButton.NextButton).setEnabled(True)
            self.wizard().button(QWizard.WizardButton.FinishButton).setEnabled(True)
        else:
            QMessageBox.critical(self, "Installation Failed", f"Installation failed:\n{message}")
            self.wizard().back()


class InstallFinishPage(QWizardPage):
    def __init__(self):
        super().__init__()
        self.setTitle("Completing the Setup Wizard")
        self.setSubTitle("Spider Manager has been successfully installed.")

        layout = QVBoxLayout()

        label = QLabel(
            "Spider Manager has been successfully installed on your computer.\n\n"
            "You can now run Spider Manager from:\n"
            "• Start Menu\n"
            "• Desktop shortcut (if created)\n\n"
            "Click Finish to exit the setup wizard."
        )
        label.setWordWrap(True)
        layout.addWidget(label)

        self.launch_checkbox = QCheckBox("Launch Spider Manager")
        self.launch_checkbox.setChecked(True)
        layout.addWidget(self.launch_checkbox)

        self.setLayout(layout)

    def get_launch_app(self):
        return self.launch_checkbox.isChecked()


# ============ Uninstall Pages ============

class UninstallWelcomePage(QWizardPage):
    def __init__(self, install_dir):
        super().__init__()
        self.install_dir = install_dir
        self.setTitle("Welcome to Spider Manager Uninstall")
        self.setSubTitle("This wizard will remove Spider Manager from your computer.")

        layout = QVBoxLayout()

        label = QLabel(
            f"This will remove Spider Manager from:\n\n"
            f"{install_dir}\n\n"
            "Click Next to continue."
        )
        label.setWordWrap(True)
        layout.addWidget(label)
        self.setLayout(layout)


class UninstallConfirmPage(QWizardPage):
    def __init__(self, install_dir):
        super().__init__()
        self.install_dir = install_dir
        self.setTitle("Confirm Uninstallation")
        self.setSubTitle("Select additional items to remove.")

        layout = QVBoxLayout()

        self.remove_shortcuts = QCheckBox("Remove desktop and Start Menu shortcuts")
        self.remove_shortcuts.setChecked(True)
        layout.addWidget(self.remove_shortcuts)

        self.remove_registry = QCheckBox("Remove registry entries and file associations")
        self.remove_registry.setChecked(True)
        layout.addWidget(self.remove_registry)

        self.remove_userdata = QCheckBox("Remove user data and settings")
        self.remove_userdata.setChecked(False)
        layout.addWidget(self.remove_userdata)

        self.setLayout(layout)

    def get_options(self):
        return {
            'remove_shortcuts': self.remove_shortcuts.isChecked(),
            'remove_registry': self.remove_registry.isChecked(),
            'remove_userdata': self.remove_userdata.isChecked()
        }


class UninstallPage(QWizardPage):
    def __init__(self, install_dir):
        super().__init__()
        self.install_dir = install_dir
        self.setTitle("Uninstalling")
        self.setSubTitle("Please wait while Spider Manager is being removed.")

        layout = QVBoxLayout()

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        layout.addWidget(self.progress_bar)

        self.status_label = QLabel("Preparing...")
        layout.addWidget(self.status_label)

        self.setLayout(layout)
        self.uninstall_thread = None

    def initializePage(self):
        confirm_page = self.wizard().page(2)
        options = confirm_page.get_options()

        self.uninstall_thread = UninstallThread(
            self.install_dir,
            options['remove_shortcuts'],
            options['remove_registry'],
            options['remove_userdata']
        )
        self.uninstall_thread.progress_updated.connect(self.update_progress)
        self.uninstall_thread.uninstall_complete.connect(self.uninstall_finished)
        self.uninstall_thread.start()

    def update_progress(self, value, message):
        self.progress_bar.setValue(value)
        self.status_label.setText(message)

    def uninstall_finished(self, success, message):
        if success:
            self.wizard().button(QWizard.WizardButton.NextButton).setEnabled(True)
            self.wizard().button(QWizard.WizardButton.FinishButton).setEnabled(True)
        else:
            QMessageBox.critical(self, "Uninstallation Failed", f"Uninstallation failed:\n{message}")
            self.wizard().back()


class UninstallFinishPage(QWizardPage):
    def __init__(self):
        super().__init__()
        self.setTitle("Completing the Uninstall Wizard")
        self.setSubTitle("Spider Manager has been successfully removed.")

        layout = QVBoxLayout()

        label = QLabel(
            "Spider Manager has been successfully removed from your computer.\n\n"
            "Click Finish to exit the uninstall wizard."
        )
        label.setWordWrap(True)
        layout.addWidget(label)

        self.setLayout(layout)


# ============ Main Wizard ============

class SetupWizard(QWizard):
    def __init__(self, source_dir, mode='install'):
        super().__init__()
        self.source_dir = source_dir
        self.mode = mode
        self.setWindowTitle("Spider Manager Setup Manager")

        # Try to set icon
        if source_dir:
            icon_path = self.source_dir / "_internal" / "resources" / "icons" / "brand" / "spider_logo.ico"
        else:
            icon_path = None
        if not icon_path or not icon_path.exists():
            icon_path = Path(__file__).parent / "resources" / "icons" / "brand" / "spider_logo.ico"
        if icon_path and icon_path.exists():
            self.setWindowIcon(QIcon(str(icon_path)))

        self.setWizardStyle(QWizard.WizardStyle.ModernStyle)
        self.resize(600, 450)

        if mode == 'install':
            self.setup_install_wizard()
        else:
            self.setup_uninstall_wizard()

    def setup_install_wizard(self):
        self.addPage(InstallWelcomePage())
        self.addPage(LicensePage())
        self.addPage(InstallLocationPage())
        self.addPage(InstallOptionsPage())
        self.addPage(InstallPage(self.source_dir))
        self.addPage(InstallFinishPage())

    def setup_uninstall_wizard(self):
        install_dir = self.find_install_location()
        self.addPage(UninstallWelcomePage(install_dir))
        self.addPage(UninstallConfirmPage(install_dir))
        self.addPage(UninstallPage(install_dir))
        self.addPage(UninstallFinishPage())

    def find_install_location(self):
        """Find installation location from registry."""
        try:
            import winreg
            # Try HKLM first
            try:
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, "Software\\SpiderManager") as key:
                    install_loc = winreg.QueryValue(key, "InstallLocation")
                    return Path(install_loc)
            except (FileNotFoundError, OSError):
                pass

            # Try HKCU as fallback
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Software\\SpiderManager") as key:
                    install_loc = winreg.QueryValue(key, "InstallLocation")
                    return Path(install_loc)
            except (FileNotFoundError, OSError):
                pass

            # Default to Program Files
            return Path("C:/Program Files/Spider Manager")
        except Exception:
            return Path("C:/Program Files/Spider Manager")

    def accept(self):
        if self.mode == 'install':
            finish_page = self.page(4)
            if finish_page.get_launch_app():
                install_path = Path(self.field("installPath"))
                exe_path = install_path / "SpiderManager.exe"
                if exe_path.exists():
                    subprocess.Popen([str(exe_path)])
        super().accept()


class ModeSelectionWizard(QWizard):
    def __init__(self, source_dir):
        super().__init__()
        self.source_dir = source_dir
        self.setWindowTitle("Spider Manager Setup Manager")

        # Try to set icon
        icon_path = Path(__file__).parent / "resources" / "icons" / "brand" / "spider_logo.ico"
        if icon_path.exists():
            self.setWindowIcon(QIcon(str(icon_path)))

        self.setWizardStyle(QWizard.WizardStyle.ModernStyle)
        self.resize(500, 350)

        self.addPage(ModeSelectionPage())

    def accept(self):
        mode_page = self.page(0)
        mode = mode_page.get_mode()

        # Create the appropriate wizard
        if mode == 'install':
            wizard = SetupWizard(self.source_dir, mode='install')
        else:
            wizard = SetupWizard(self.source_dir, mode='uninstall')

        wizard.exec()
        super().accept()


def main():
    app = QApplication(sys.argv)

    # Check for command line arguments
    if '--uninstall' in sys.argv:
        # Uninstall mode directly - find install location from registry
        script_dir = Path(__file__).parent
        source_dir = script_dir / "dist" / "SpiderManager"
        if not source_dir.exists():
            source_dir = None  # Will use registry to find install location
        wizard = SetupWizard(source_dir, mode='uninstall')
        wizard.show()
    else:
        # Show mode selection
        script_dir = Path(__file__).parent
        source_dir = script_dir / "dist" / "SpiderManager"

        if not source_dir.exists():
            QMessageBox.critical(
                None,
                "Installation Files Not Found",
                f"Could not find Spider Manager files at:\n{source_dir}\n\n"
                "Please ensure you have built the application first."
            )
            sys.exit(1)

        wizard = ModeSelectionWizard(source_dir)
        wizard.show()

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
