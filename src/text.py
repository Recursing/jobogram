"""Split Telegram text without losing content or splitting UTF-16 characters."""


def utf16_length(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def split_text(text: str, limit: int = 4000) -> list[str]:
    if limit < 2:
        raise ValueError("text limit must allow a complete Unicode character")
    chunks = []
    while text:
        end, units = 0, 0
        for char in text:
            width = 2 if ord(char) > 0xFFFF else 1
            if units + width > limit:
                break
            units += width
            end += 1
        if end < len(text):
            boundary = text.rfind("\n\n", 0, end)
            if boundary > 0:
                end = boundary + 2
            else:
                boundary = text.rfind("\n", 0, end)
                if boundary > 0:
                    end = boundary + 1
        chunks.append(text[:end])
        text = text[end:]
    return chunks
