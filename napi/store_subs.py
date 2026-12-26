import os
from typing import Optional


def get_target_path_for_subtitle(movie_path: str, subdir: bool = False, suffix: Optional[str] = None) -> str:
    movie_name = os.path.splitext(os.path.basename(movie_path))[0]
    if suffix is not None:
        suffix = suffix.strip(".")
        if not suffix or any(separator in suffix for separator in (os.sep, "/", "\\")):
            raise ValueError("Subtitle suffix must be a non-empty filename suffix")
        movie_name += "." + suffix
    directory = os.path.dirname(movie_path)
    if subdir:
        directory = os.path.join(directory, "subtitles")
    return os.path.join(directory, movie_name + ".srt")


def store_subtitles(subtitles_path: str, binary_subs: bytes) -> str:
    directory = os.path.dirname(subtitles_path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    with open(subtitles_path, "wb") as subtitles_file:
        subtitles_file.write(binary_subs)
    return subtitles_path
