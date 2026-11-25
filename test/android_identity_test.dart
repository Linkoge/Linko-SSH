import 'dart:io';

import 'package:flutter_test/flutter_test.dart';

/// Linko installs beside the original Kammel app, so nothing bound to the
/// installed identity may use the original application id.
void main() {
  const original = 'com.antigravity.terminalagent.terminal_agent';
  final gradle = File('android/app/build.gradle.kts').readAsStringSync();
  final manifest =
      File('android/app/src/main/AndroidManifest.xml').readAsStringSync();

  test('applicationId is com.linko.ssh; namespace stays the Kotlin package', () {
    expect(RegExp(r'applicationId\s*=\s*"com\.linko\.ssh"').hasMatch(gradle),
        isTrue);
    expect(gradle, contains('namespace = "$original"'));
  });

  test('manifest never hardcodes the original id', () {
    expect(manifest.contains(original), isFalse);
  });

  test('manifest authorities/permissions are tied to \${applicationId}', () {
    for (final m in RegExp(r'android:authorities="([^"]*)"').allMatches(manifest)) {
      expect(m.group(1), contains(r'${applicationId}'));
    }
    for (final m in RegExp(r'<permission[^>]*android:name="([^"]*)"')
        .allMatches(manifest)) {
      expect(m.group(1), contains(r'${applicationId}'));
    }
  });

  test('only arm64-v8a native libraries are packaged', () {
    expect(gradle, contains('abiFilters += listOf("arm64-v8a")'));
    for (final abi in ['armeabi-v7a', 'x86_64']) {
      expect(gradle, contains('lib/$abi/**'));
    }
  });

  test('launcher label reads Linko SSH', () {
    expect(manifest, contains('android:label="Linko SSH"'));
  });
}
