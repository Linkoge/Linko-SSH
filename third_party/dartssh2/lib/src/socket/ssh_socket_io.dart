import 'dart:async';
import 'dart:io';
import 'dart:typed_data';

import 'package:dartssh2/src/socket/ssh_socket.dart';

Future<SSHSocket> connectNativeSocket(
  String host,
  int port, {
  Duration? timeout,
}) async {
  final socket = await Socket.connect(host, port, timeout: timeout);
  // Linko patch: Dart leaves Nagle's algorithm on, so an interactive keystroke
  // (a lone ^C) waited for the ACK of whatever was sent before it — window
  // adjusts streamed while a TUI redraws, an earlier key — and, against the
  // peer's delayed ACK, arrived hundreds of milliseconds late. OpenSSH sets
  // TCP_NODELAY on interactive sessions for the same reason.
  try {
    socket.setOption(SocketOption.tcpNoDelay, true);
  } catch (_) {/* not a TCP socket */}
  return _SSHNativeSocket._(socket);
}

class _SSHNativeSocket implements SSHSocket {
  final Socket _socket;

  _SSHNativeSocket._(this._socket);

  @override
  Stream<Uint8List> get stream => _socket;

  @override
  StreamSink<List<int>> get sink => _socket;

  @override
  Future<void> close() async {
    await _socket.close();
  }

  @override
  Future<void> get done => _socket.done;

  @override
  void destroy() {
    _socket.destroy();
  }

  @override
  String toString() {
    final address = '${_socket.remoteAddress.host}:${_socket.remotePort}';
    return '_SSHNativeSocket($address)';
  }
}
