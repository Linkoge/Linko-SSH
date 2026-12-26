import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:terminal_agent/models/connection_profile.dart';

/// A throwaway OpenSSH server on a spare loopback port, for tests that need a
/// real PTY, a real `window-change` and a real tmux on the other end.
///
/// Everything it touches lives in one temporary directory: host key, client
/// key, `$HOME` and tmux socket, so it can never reach the developer's own tmux
/// server or dotfiles. Available only where sshd, ssh-keygen, tmux and python3
/// are installed ([isAvailable]); callers skip otherwise.
class SshdFixture {
  SshdFixture._(
    this.root,
    this._socketDir,
    this.port,
    this._process,
    this.privateKey,
  );

  final Directory root;
  final Directory _socketDir;
  final int port;
  final Process _process;
  final String privateKey;

  static const _sshd = '/usr/sbin/sshd';
  static const _tools = ['ssh-keygen', 'tmux', 'python3', 'bash'];

  static bool get isAvailable =>
      Platform.isLinux &&
      File(_sshd).existsSync() &&
      _tools.every((t) => Process.runSync('which', [t]).exitCode == 0);

  /// What the remote side runs instead of the user's login shell: the dialog
  /// TUI ([tui]) or a bare bash. Also the command of every tmux window.
  static Future<SshdFixture> start({
    bool tui = true,
    bool alt = false,
    String extraConfig = '',
  }) async {
    final root = await Directory.systemTemp.createTemp('linko-sshd-');
    final home = Directory('${root.path}/home')..createSync();
    for (final name in ['host', 'client']) {
      final made = await Process.run('ssh-keygen', [
        '-q',
        '-t',
        'ed25519',
        '-N',
        '',
        '-f',
        '${root.path}/$name',
      ]);
      if (made.exitCode != 0) throw StateError('ssh-keygen: ${made.stderr}');
    }
    File(
      '${root.path}/authorized_keys',
    ).writeAsStringSync(File('${root.path}/client.pub').readAsStringSync());

    final fixture = File('test/fixtures/tui_dialog.py').absolute.path;
    final program = tui
        ? "python3 '$fixture'${alt ? ' --alt' : ''}"
        : 'bash --norc --noprofile -i';
    final conf = File('${root.path}/tmux.conf')
      ..writeAsStringSync(
        'set -g default-command "$program"\nset -g status off\n',
      );
    final bin = Directory('${root.path}/bin')..createSync();
    final tmuxExecutable = (await Process.run('which', [
      'tmux',
    ])).stdout.toString().trim();
    // UNIX socket paths on Linux are limited to 107 bytes. Use a short path
    // for the socket alone so test data can still go in a disk-backed TMPDIR.
    final socketDir = Directory('/tmp').createTempSync('linko-tmux-');
    final tmux = File('${bin.path}/tmux')
      ..writeAsStringSync(
        '#!/bin/sh\nexec "$tmuxExecutable" -S "${socketDir.path}/s" '
        '-f "${conf.path}" "\$@"\n',
      );
    final env =
        'HOME="${home.path}" PATH="${bin.path}:\$PATH" '
        "LINKO_EVENTS='${root.path}/events' PS1='prompt> ' LC_ALL=C.UTF-8";
    final wrapper = File('${root.path}/wrapper.sh')
      ..writeAsStringSync('''
#!/bin/sh
export $env
cd "\$HOME"
if [ -n "\$SSH_ORIGINAL_COMMAND" ]; then
  exec sh -c "\$SSH_ORIGINAL_COMMAND"
fi
exec $program
''');
    await Process.run('chmod', ['700', wrapper.path, tmux.path, root.path]);

    final probe = await ServerSocket.bind(InternetAddress.loopbackIPv4, 0);
    final port = probe.port;
    await probe.close();

    File('${root.path}/sshd_config').writeAsStringSync('''
ListenAddress 127.0.0.1
Port $port
HostKey ${root.path}/host
PidFile ${root.path}/pid
AuthorizedKeysFile ${root.path}/authorized_keys
StrictModes no
UsePAM no
PasswordAuthentication no
Subsystem sftp /usr/lib/openssh/sftp-server
ForceCommand ${wrapper.path}
$extraConfig
''');
    final process = await Process.start(_sshd, [
      '-D',
      '-e',
      '-f',
      '${root.path}/sshd_config',
    ]);
    final errors = StringBuffer();
    process.stdout.drain<void>();
    process.stderr.transform(utf8.decoder).listen(errors.write);
    for (var i = 0; ; i++) {
      try {
        (await Socket.connect('127.0.0.1', port)).destroy();
        break;
      } catch (_) {
        if (i > 50) {
          process.kill();
          throw StateError('sshd did not start: $errors');
        }
        await Future<void>.delayed(const Duration(milliseconds: 100));
      }
    }
    return SshdFixture._(
      root,
      socketDir,
      port,
      process,
      File('${root.path}/client').readAsStringSync(),
    );
  }

  ConnectionProfile profile({
    bool tmux = false,
    String name = 'fixture',
    int? viaPort,
  }) => ConnectionProfile(
    id: 'fixture',
    name: name,
    host: '127.0.0.1',
    port: viaPort ?? port,
    username:
        Platform.environment['USER'] ??
        Platform.environment['LOGNAME'] ??
        'root',
    privateKey: privateKey,
    useTmux: tmux,
  );

  /// What the TUI has logged so far, one entry per line.
  List<String> get events {
    final file = File('${root.path}/events');
    return file.existsSync() ? file.readAsLinesSync() : const [];
  }

  /// Every byte the TUI received, as hex.
  String get input => events
      .where((e) => e.startsWith('in '))
      .map((e) => e.substring(3))
      .join();

  /// `rows cols` as the TUI last saw them.
  String? get size => events
      .where((e) => e.startsWith('start ') || e.startsWith('winch '))
      .map((e) => e.substring(e.indexOf(' ') + 1))
      .lastOrNull;

  Future<ProcessResult> tmux(List<String> args) =>
      Process.run('${root.path}/bin/tmux', args);

  /// Kills every live connection but keeps the server listening.
  ///
  /// Every descendant of the listener goes, not only its children: since
  /// OpenSSH 10 the network side of a connection lives in a grandchild
  /// (`sshd-session`'s own child), and killing only the monitor left the TCP
  /// connection up. A daemonised tmux server is reparented away from sshd, so
  /// it survives — which is exactly what a reconnect has to find.
  Future<void> dropConnections() async {
    final victims = <String>[];
    var parents = ['${_process.pid}'];
    while (parents.isNotEmpty) {
      final next = <String>[];
      for (final parent in parents) {
        final found = await Process.run('pgrep', ['-P', parent]);
        next.addAll(
          (found.stdout as String)
              .split('\n')
              .map((l) => l.trim())
              .where((l) => l.isNotEmpty),
        );
      }
      victims.addAll(next);
      parents = next;
    }
    if (victims.isNotEmpty) await Process.run('kill', ['-KILL', ...victims]);
  }

  Future<void> stop() async {
    await tmux(['kill-server']);
    await dropConnections();
    _process.kill();
    await _process.exitCode;
    try {
      await _socketDir.delete(recursive: true);
      await root.delete(recursive: true);
    } catch (_) {
      /* a process on its way out may still hold it */
    }
  }
}

/// Polls [condition] until it holds. Real time, not fake: the other end is a
/// real process.
Future<void> eventually(
  bool Function() condition, {
  Duration timeout = const Duration(seconds: 10),
  String? reason,
}) async {
  final deadline = DateTime.now().add(timeout);
  while (!condition()) {
    if (DateTime.now().isAfter(deadline)) {
      throw TimeoutException(reason ?? 'condition never held');
    }
    await Future<void>.delayed(const Duration(milliseconds: 20));
  }
}
