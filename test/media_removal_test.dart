import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:terminal_agent/providers/app_state.dart';

/// The built-in video/audio player and PDF viewer are temporarily removed
/// (README → "Temporarily removed"). Those files must take the external-open
/// path (open_filex over a temp copy), and the heavy packages must stay out.
void main() {
  group('media and PDF open externally', () {
    for (final name in [
      'a.pdf', 'A.PDF', 'v.mp4', 'v.MKV', 'v.mov', 'v.webm', 'v.3gp',
      'm.mp3', 'm.flac', 'm.opus', 'm.m4a', 'm.wav',
      'd.docx', 'z.zip',
    ]) {
      test(name, () {
        expect(AppState.isOfficeOrExternalDocumentPath('/srv/x/$name'), isTrue);
      });
    }

    for (final name in [
      'a.png', 'a.jpg', 'a.svg', 'README.md', 'main.dart', 'notes.txt',
      'Makefile', 'x.pdf.txt',
    ]) {
      test('$name keeps its in-app viewer/editor', () {
        expect(AppState.isOfficeOrExternalDocumentPath('/srv/x/$name'),
            isFalse);
      });
    }
  });

  group('removed dependencies stay absent', () {
    const banned = ['media_kit', 'pdfrx', 'pdfium', 'libmpv'];

    test('pubspec.yaml and pubspec.lock', () {
      for (final f in ['pubspec.yaml', 'pubspec.lock']) {
        final text = File(f).readAsStringSync();
        for (final b in banned) {
          expect(text.contains(b), isFalse, reason: '$f mentions $b');
        }
      }
    });

    test('no Dart source imports them', () {
      for (final dir in ['lib', 'test']) {
        for (final e in Directory(dir).listSync(recursive: true)) {
          if (e is! File || !e.path.endsWith('.dart')) continue;
          if (e.path.endsWith('media_removal_test.dart')) continue;
          final text = e.readAsStringSync();
          for (final b in ['package:media_kit', 'package:pdfrx']) {
            expect(text.contains(b), isFalse, reason: '${e.path} imports $b');
          }
        }
      }
    });

    test('viewer files are gone', () {
      for (final f in [
        'lib/views/video_view.dart',
        'lib/views/audio_view.dart',
        'lib/views/pdf_view.dart',
        'lib/widgets/media_playback_bar.dart',
      ]) {
        expect(File(f).existsSync(), isFalse, reason: f);
      }
    });
  });
}
