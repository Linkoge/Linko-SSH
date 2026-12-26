// ignore_for_file: implementation_imports
import 'dart:io';

import 'package:dartssh2/dartssh2.dart';
import 'package:dartssh2/src/message/msg_channel.dart';
import 'package:dartssh2/src/ssh_channel.dart';
import 'package:dartssh2/src/ssh_message.dart';
import 'package:flutter/material.dart';
import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:xterm/xterm.dart';

/// In-process halves of the "Claude Code over SSH" fixes. The end-to-end
/// versions (real sshd, real tmux) are in `ssh_terminal_live_test.dart`.
String _copy(Terminal t, {int fromY = 0, int? toY}) {
  final b = t.buffer;
  return b
      .getText(
        BufferRangeLine(
          CellOffset(0, fromY),
          CellOffset(b.viewWidth, toY ?? b.height - 1),
        ),
      )
      .replaceFirst(RegExp(r'\n+$'), ''); // the empty rows below the text
}

void main() {
  group('copy keeps blank cells as spaces', () {
    test('words placed with cursor moves copy with their spaces', () {
      // How Ink (Claude Code) draws: no space characters, cursor-forward.
      final t = Terminal()..resize(40, 5);
      t.write('Accessing\x1b[1Cworkspace:\r\n\x1b[1C>\x1b[1C1.\x1b[3CYes');
      expect(_copy(t), 'Accessing workspace:\n > 1.   Yes');
    });

    test('trailing whitespace is trimmed per line, inner spaces kept', () {
      final t = Terminal()..resize(30, 4);
      t.write('a  b    \r\nc\x1b[5C\r\n');
      expect(_copy(t), 'a  b\nc');
    });

    test('a selection inside a line keeps its gaps', () {
      final t = Terminal()..resize(30, 2);
      t.write('one\x1b[2Ctwo\x1b[2Cthree');
      final text = t.buffer.getText(
        BufferRangeLine(const CellOffset(2, 0), const CellOffset(12, 0)),
      );
      expect(text, 'e  two  th');
    });

    test('a soft wrap at a blank does not glue the words together', () {
      final t = Terminal()..resize(6, 4);
      // "abcde" + one blank cell fill the row; "fg" wraps onto the next one.
      // (The blank is made by erasing the last cell after the wrap.)
      t.write('abcdeXfg\x1b[1;6H\x1b[1X');
      expect(t.buffer.lines[1].isWrapped, isTrue);
      expect(_copy(t), 'abcde fg');
    });

    test('wrapped block selection preserves the selected blank cells', () {
      final t = Terminal()..resize(6, 4);
      t.write('aXxxxxnext\x1b[1;2H\x1b[3X');
      final selection = BufferRangeBlock(
        const CellOffset(0, 0),
        const CellOffset(4, 1),
      );
      expect(t.buffer.getText(selection), 'a   next');
    });

    test('wide glyphs are not followed by a phantom space', () {
      final t = Terminal()..resize(20, 2);
      t.write('世界\x1b[1Cok');
      expect(_copy(t), '世界 ok');
    });

    test('erase-to-cursor at column 0 neither throws nor misses the cell', () {
      final t = Terminal()..resize(10, 2);
      t.write('abc\r\x1b[1K');
      expect(_copy(t), ' bc');
      t.write('\x1b[3G\x1b[1K');
      expect(_copy(t), '');
    });
  });

  test('one-column reflow consumes wide cells and reaches later text', () {
    final t = Terminal(maxLines: 32)..resize(10, 3);
    t.write('a界b');
    t.resize(1, 3);
    expect(t.viewWidth, 1);
    expect(t.buffer.height, lessThan(10));
    expect(_copy(t), contains('b'));
  });

  testWidgets('viewport pixel changes are sent even on the same cell grid', (
    tester,
  ) async {
    final sizes = <(int, int, int, int)>[];
    final terminal = Terminal(
      onResize: (cols, rows, width, height) =>
          sizes.add((cols, rows, width, height)),
    );
    final view = GlobalKey<TerminalViewState>();
    Future<void> layout(Size size) => tester.pumpWidget(
      MaterialApp(
        home: Center(
          child: SizedBox.fromSize(
            size: size,
            child: TerminalView(terminal, key: view),
          ),
        ),
      ),
    );

    await layout(const Size(400, 300));
    final cell = view.currentState!.renderTerminal.cellSize;
    final width = (30.25 * cell.width).ceil();
    final height = (12.25 * cell.height).ceil();
    await layout(Size(width.toDouble(), height.toDouble()));
    expect(sizes.last, (30, 12, width, height));

    await layout(Size(width + 1.0, height.toDouble()));
    expect(sizes.last, (30, 12, width + 1, height));
    final updates = sizes.length;
    await layout(Size(width.toDouble(), cell.height / 2));
    expect(sizes, hasLength(updates));
  });

  group('the IME is not restarted by injected keys', () {
    testWidgets('quick-key taps on an untouched field cost no round trip', (
      tester,
    ) async {
      final terminal = Terminal(maxLines: 50);
      final output = <String>[];
      terminal.onOutput = output.add;
      final viewKey = GlobalKey<TerminalViewState>();
      await tester.pumpWidget(
        MaterialApp(
          home: Scaffold(
            body: SizedBox(
              width: 400,
              height: 300,
              child: TerminalView(
                terminal,
                key: viewKey,
                autofocus: true,
                deleteDetection: true,
              ),
            ),
          ),
        ),
      );
      await tester.pumpAndSettle();

      var restarts = 0;
      tester.binding.defaultBinaryMessenger.setMockMethodCallHandler(
        SystemChannels.textInput,
        (call) async {
          if (call.method == 'TextInput.setEditingState') restarts++;
          return null;
        },
      );

      // What TerminalTab._sendTerminalKey does before every ^C tap.
      for (var i = 0; i < 5; i++) {
        viewKey.currentState!.resetInputConnection();
      }
      expect(
        restarts,
        0,
        reason: 'an untouched sentinel buffer needs no setEditingState',
      );

      // Once something was typed, the reset still clears the keyboard's copy.
      tester.testTextInput.updateEditingValue(
        const TextEditingValue(
          text: '  ls  ',
          selection: TextSelection.collapsed(offset: 4),
        ),
      );
      await tester.pump();
      expect(output.join(), 'ls');
      viewKey.currentState!.resetInputConnection();
      viewKey.currentState!.resetInputConnection();
      expect(restarts, 1);
      tester.binding.defaultBinaryMessenger.setMockMethodCallHandler(
        SystemChannels.textInput,
        null,
      );
    });
  });

  group('dartssh2 does not hold keystrokes back', () {
    test(
      'the SSH socket disables Nagle',
      () async {
        final server = await ServerSocket.bind(InternetAddress.loopbackIPv4, 0);
        addTearDown(server.close);
        server.listen((s) => s.destroy());
        final ssh = await SSHSocket.connect('127.0.0.1', server.port);
        addTearDown(ssh.destroy);
        final raw = (ssh.sink as Socket).getRawOption(
          RawSocketOption(
            RawSocketOption.levelTcp,
            1 /* TCP_NODELAY */,
            Uint8List(4),
          ),
        );
        expect(
          raw.any((b) => b != 0),
          isTrue,
          reason: 'with Nagle on, a lone ^C waits for the previous ACK',
        );
      },
      skip: Platform.isLinux ? false : 'TCP_NODELAY probe is Linux-specific',
    );

    test(
      'incoming data is acknowledged per half window, not per packet',
      () async {
        final sent = <SSHMessage>[];
        const window = 1024 * 1024;
        final controller = SSHChannelController(
          localId: 0,
          localMaximumPacketSize: 32768,
          localInitialWindowSize: window,
          remoteId: 0,
          remoteInitialWindowSize: window,
          remoteMaximumPacketSize: 32768,
          sendMessage: sent.add,
        );
        controller.channel.stream.listen((_) {});
        final chunk = Uint8List(16 * 1024);
        // 3/4 of the window in 48 packets: one adjust at the half, not 48.
        for (var i = 0; i < 48; i++) {
          controller.handleMessage(
            SSH_Message_Channel_Data(recipientChannel: 0, data: chunk),
          );
        }
        await Future<void>.delayed(Duration.zero);
        final adjusts = sent.whereType<SSH_Message_Channel_Window_Adjust>();
        expect(adjusts.length, 1);
        expect(adjusts.single.bytesToAdd, window ~/ 2);
        controller.destroy();
      },
    );

    test('closing a channel whose transport died does not throw', () {
      final controller = SSHChannelController(
        localId: 0,
        localMaximumPacketSize: 32768,
        localInitialWindowSize: 65536,
        remoteId: 0,
        remoteInitialWindowSize: 65536,
        remoteMaximumPacketSize: 32768,
        sendMessage: (_) => throw SSHStateError('Transport is closed'),
      );
      expect(controller.destroy, returnsNormally);
    });
  });

  test('nothing in the app types a PROMPT_COMMAND into the remote shell', () {
    // Bug: every connect typed `PROMPT_COMMAND=…` + Enter and a `cd '<home>'`
    // into the PTY; under a re-attached tmux that answered Claude's prompts.
    // The live test proves no bytes arrive; this keeps the seed from coming
    // back where no sshd is available to run that test.
    final source = File('lib/providers/app_state.dart').readAsStringSync();
    expect(source.contains("PROMPT_COMMAND='"), isFalse);
    expect(source.contains('_seedCwdReporting('), isFalse);
  });
}
