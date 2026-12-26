import 'package:flutter_test/flutter_test.dart';
import 'package:shared_preferences/shared_preferences.dart';
import 'package:terminal_agent/l10n/l10n.dart';
import 'package:terminal_agent/providers/app_state.dart';
import 'package:xterm/xterm.dart';

import 'support/sshd_fixture.dart';

/// The headless console test: [AppState] connects with dartssh2 to a real,
/// throwaway OpenSSH server on loopback, with and without tmux, and the remote
/// "agent" is `test/fixtures/tui_dialog.py` — a fake Claude Code trust dialog
/// that positions words with cursor moves, redraws on SIGWINCH and logs every
/// byte it receives. That log is what lets these tests say "nothing was typed
/// into the PTY" and "^C arrived once" about the far end of a real channel.
///
/// Skipped where sshd/tmux/python3 are missing; the in-process halves of the
/// same guarantees live in `terminal_reliability_test.dart`.
///
/// Small and bounded on purpose: one sshd per test, a few seconds each.
String _screen(Terminal t) {
  final b = t.buffer;
  return b.getText(
    BufferRangeLine(
      CellOffset(0, b.scrollBack),
      CellOffset(b.viewWidth, b.height - 1),
    ),
  );
}

const _dialog = [
  'Accessing workspace:',
  '/home/user/project',
  'Quick safety check: is this yours?',
  'Security guide',
  '> 1. Yes, I trust this folder',
  '2. No, exit',
  'Enter to confirm',
];

void main() {
  TestWidgetsFlutterBinding.ensureInitialized();

  final skip = SshdFixture.isAvailable
      ? false
      : 'needs /usr/sbin/sshd, ssh-keygen, tmux and python3';

  Future<(SshdFixture, AppState)> connect({bool tmux = false}) async {
    final fixture = await SshdFixture.start();
    addTearDown(fixture.stop);
    SharedPreferences.setMockInitialValues({'onboarding_seen_v1': true});
    final state = AppState();
    state.hostKeyConfirm = (_) async => true;
    await state.connectToSSH(fixture.profile(tmux: tmux));
    // The first layout lands while the connection is still being negotiated:
    // the old code had no onResize listener yet and the remote kept 80x24.
    state.activeSession!.terminal.resize(50, 16);
    addTearDown(() {
      for (var i = state.sessions.length - 1; i >= 0; i--) {
        state.closeSession(i);
      }
    });
    return (fixture, state);
  }

  void expectWholeDialog(Terminal t) {
    final screen = _screen(t);
    for (final line in _dialog) {
      expect(screen, contains(line), reason: 'dialog cut off:\n$screen');
    }
  }

  for (final tmux in [false, true]) {
    group('tmux=$tmux', () {
      test(
        'connecting types nothing and the dialog is drawn whole',
        () async {
          final (f, s) = await connect(tmux: tmux);
          final t = s.activeSession!.terminal;
          await eventually(
            () => f.size == '16 50',
            reason:
                'remote never learned the laid-out size: ${f.events}\n${_screen(t)}',
          );
          // Longer than the old PROMPT_COMMAND delay (900ms) and the explorer
          // listing that used to follow the connect with a `cd`.
          await Future<void>.delayed(const Duration(milliseconds: 1200));
          expect(
            f.input,
            isEmpty,
            reason: 'bytes reached the PTY on connect: ${f.events}',
          );
          await eventually(
            () => _dialog.every(_screen(t).contains),
            reason: 'dialog never complete:\n${_screen(t)}',
          );
          expectWholeDialog(t);
          expect(s.activeSession!.terminalCwd, isNull);
          expect(s.activeSession!.currentPath, '${f.root.path}/home');
          expect(
            f.events.first,
            'start 16 50',
            reason: 'pty-req did not carry the initial layout',
          );
        },
        timeout: const Timeout(Duration(seconds: 40)),
      );

      test(
        'a burst of resizes ends at the final size',
        () async {
          final (f, s) = await connect(tmux: tmux);
          final t = s.activeSession!.terminal;
          await eventually(() => f.size != null);
          // The soft keyboard sliding in: many sizes inside one debounce window.
          for (var rows = 30; rows >= 14; rows--) {
            t.resize(60, rows);
          }
          await eventually(
            () => f.size == '14 60',
            reason: 'final size dropped: ${f.events}',
          );
          await eventually(
            () => _dialog.every(_screen(t).contains),
            reason: 'dialog never complete:\n${_screen(t)}',
          );
          expect(f.input, isEmpty);
        },
        timeout: const Timeout(Duration(seconds: 40)),
      );

      test(
        'a resize while the shell is opening is not lost',
        () async {
          final fixture = await SshdFixture.start();
          addTearDown(fixture.stop);
          SharedPreferences.setMockInitialValues({'onboarding_seen_v1': true});
          final s = AppState();
          s.hostKeyConfirm = (_) async => true;
          addTearDown(() {
            for (var i = s.sessions.length - 1; i >= 0; i--) {
              s.closeSession(i);
            }
          });
          await s.connectToSSH(fixture.profile(tmux: tmux));
          final t = s.activeSession!.terminal..resize(50, 16);
          // Lands right after authentication, while `shell()` / `execute()` is
          // still waiting for the channel: the old code had no listener there
          // yet and the remote kept the pty-req size for good.
          var fired = false;
          void onWrite() {
            if (fired || !_screen(t).contains('Abriendo terminal shell')) {
              return;
            }
            fired = true;
            Future<void>.delayed(Duration.zero, () => t.resize(42, 13));
          }

          t.addListener(onWrite);
          await eventually(() => fired);
          t.removeListener(onWrite);
          await eventually(
            () => fixture.size == '13 42',
            reason:
                'resize during shell open was lost: ${fixture.events}\n${_screen(t)}',
          );
          await eventually(
            () => _dialog.every(_screen(t).contains),
            reason: 'dialog never complete:\n${_screen(t)}',
          );
        },
        timeout: const Timeout(Duration(seconds: 40)),
      );

      test(
        '^C arrives at once and once per tap',
        () async {
          final (f, s) = await connect(tmux: tmux);
          await eventually(() => f.size == '16 50');

          s.activeSession!.terminal.write('\x1b[?2004h');
          s.toggleCtrl();
          s.toggleShift();
          final watch = Stopwatch()..start();
          s.sendTerminalInput('\x03');
          await eventually(
            () => f.input.isNotEmpty,
            timeout: const Duration(milliseconds: 500),
          );
          watch.stop();
          expect(f.input, '03');
          expect(watch.elapsedMilliseconds, lessThan(500));
          expect(s.ctrlArmed, isFalse);
          expect(s.shiftArmed, isFalse);

          s.sendTerminalInput('\x03');
          await eventually(
            () => f.events.contains('exit'),
            timeout: const Duration(milliseconds: 500),
            reason: 'second ^C lost: ${f.events}',
          );
          expect(f.input, '0303');
        },
        timeout: const Timeout(Duration(seconds: 40)),
      );

      test(
        'reconnect redraws after an interrupted OSC and sends no input',
        () async {
          final (f, s) = await connect(tmux: tmux);
          final session = s.activeSession!;
          await eventually(() => f.size == '16 50');
          session.terminal.write('\x1b]7;file://fixture/project%20dir\x1b\\');
          expect(session.terminalCwd, '/project dir');
          // Simulate a drop during an OSC title update, before its terminator
          // and the rest of the remote repaint arrive.
          session.terminal.write('\x1b[2J\x1b[H\x1b]2;updating');
          await f.dropConnections();
          await eventually(
            () => session.connectionStatus == ConnectionStatus.disconnected,
            reason: 'drop not noticed: ${session.connectionStatus}',
          );
          expect(
            _screen(session.terminal),
            contains(tr('Conexión cerrada por el servidor.')),
          );
          // The keyboard moved while there was no connection to tell.
          session.terminal.resize(44, 15);
          await s.reconnectSession(session);
          expect(session.terminalCwd, isNull);
          await eventually(
            () => f.size == '15 44',
            reason: 'reconnect kept the old size: ${f.events}',
          );
          await Future<void>.delayed(const Duration(milliseconds: 2000));
          expect(
            f.input,
            isEmpty,
            reason: 'bytes reached the PTY on reconnect: ${f.events}',
          );
          expect(
            f.events.where((e) => e.startsWith('start ')).length,
            tmux ? 1 : 2,
            reason: 'tmux must reattach to the original process',
          );
          await eventually(
            () => _dialog.every(_screen(session.terminal).contains),
            reason: 'dialog never complete:\n${_screen(session.terminal)}',
          );
        },
        timeout: const Timeout(Duration(seconds: 40)),
      );
    }, skip: skip);
  }
}
