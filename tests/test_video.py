import asyncio
import socket

import video


async def first(parts, n):
    return [await anext(parts) for _ in range(n)]


def test_frames_are_paced_and_complete():
    now, slept = [0.0], []

    async def sleep(s):
        slept.append(s)
        now[0] += s

    start, a, b, _ = asyncio.run(first(
        video.stream(lambda: b"JPEG", fps=10, clock=lambda: now[0], sleep=sleep), 4))
    assert start == b"--frame\r\n"
    assert a == b == (b"Content-Type: image/jpeg\r\nContent-Length: 4\r\n\r\n"
                      b"JPEG\r\n--frame\r\n")
    assert slept == [0.1, 0.1]


def test_slow_network_skips_to_the_newest_frame():
    now, slept = [0.0], []

    async def sleep(s):
        slept.append(s)

    async def go():
        parts = video.stream(lambda: str(now[0]).encode(), fps=10,
                             clock=lambda: now[0], sleep=sleep)
        await anext(parts)
        assert b"0.0" in await anext(parts)
        now[0] = 3.0  # the send blocked for 3 s
        assert b"3.0" in await anext(parts)
        assert slept == [0.0]  # already late: no extra wait
    asyncio.run(go())


def test_stream_waits_for_the_first_picture_and_ends_with_the_camera():
    pictures = iter([b"", b"", b"JPEG", None])

    async def sleep(s):
        pass

    async def go():
        return [p async for p in video.stream(lambda: next(pictures), sleep=sleep)]
    assert len(asyncio.run(go())) == 2      # the opening boundary and one picture
    assert video.jpeg(None) is None and video.jpeg([0]) == b""


def test_send_buffer_is_small():
    a, b = socket.socketpair()
    with a, b:
        video.limit_backlog(a)
        assert a.getsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF) <= 4 * video.SEND_BUFFER
    video.limit_backlog(None)  # no socket in the request: leave it alone
