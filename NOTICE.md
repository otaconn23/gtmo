# Third-party software notices

GTMO's Windows executable bundles the Python runtime, Qt for Python (PySide6 Essentials) and PyInstaller. ExifTool and Android Debug Bridge are not embedded in the executable. When a workflow needs either tool, GTMO downloads the official distribution, verifies the publisher checksum where available and stores the managed installation in the user's application-data directory. The application handles this automatically.

## ExifTool

ExifTool is written by Phil Harvey. Its official distribution may be redistributed under the same terms as Perl (the Perl Artistic License or GNU GPL). GTMO obtains the official Windows command-line executable and its required exiftool_files support resources from the official publisher.

Project and licensing information: https://exiftool.org/

## Android Debug Bridge

GTMO obtains Android Debug Bridge and its required Windows support libraries from Google's official Android SDK Platform-Tools archive. The application asks for acceptance of the applicable Android SDK licence terms before downloading. Google's complete Platform-Tools NOTICE.txt is retained with the managed installation.

The relevant Android Open Source Project components are governed by their respective open-source licences; see the downloaded notice for full third-party attributions and licence texts.

Project: https://android.googlesource.com/platform/packages/modules/adb/
Licence terms: https://developer.android.com/studio/terms

## PyInstaller

PyInstaller is distributed under the GNU General Public License with a special exception that permits bundling PyInstaller with non-GPL applications. Licence information: https://pyinstaller.org/

## Qt for Python (PySide6 Essentials)

PySide6 and Qt are distributed under their applicable LGPL/GPL or commercial licensing terms. See https://doc.qt.io/qtforpython-6/licenses.html and https://www.qt.io/licensing/.
