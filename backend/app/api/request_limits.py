from fastapi import HTTPException, Request


CALLBACK_BODY_LIMIT = 512 * 1024


def content_length_exceeds(request: Request, limit: int) -> bool:
    length = request.headers.get("Content-Length")
    if length is None:
        return False
    try:
        return int(length) > limit
    except ValueError:
        # 服务器通常会先拒绝非法长度。若请求已到达应用，则以实际读取量为准。
        return False


async def read_callback_body(request: Request) -> bytes:
    if content_length_exceeds(request, CALLBACK_BODY_LIMIT):
        raise HTTPException(413, "回调请求体超出大小上限")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > CALLBACK_BODY_LIMIT:
            raise HTTPException(413, "回调请求体超出大小上限")
        body.extend(chunk)
    return bytes(body)
