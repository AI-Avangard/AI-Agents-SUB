"""Исключения приложения."""


class AppError(Exception):
    pass


class ConfigError(AppError):
    """Неверная конфигурация."""


class ConfigMismatch(AppError):
    """Системная несовместимость (модель не найдена, размерность вектора). Не лечится повтором."""


class ServiceUnavailable(AppError):
    """Ollama/Qdrant недоступны или отвечают ошибкой 5xx. Лечится повтором позже."""


class HttpStatusError(AppError):
    def __init__(self, status, body=b""):
        super().__init__(f"HTTP {status}: {body[:200]!r}")
        self.status = status
        self.body = body


class LLMError(AppError):
    """Некорректный ответ модели."""


class VectorStoreError(AppError):
    pass


class ExtractError(AppError):
    """Файл не удалось прочитать."""


class ImportFailure(AppError):
    """Источник импорта некорректен или небезопасен."""


class PathError(AppError):
    """Путь вне рабочей папки, symlink/reparse point и т.п."""


class NotFound(AppError):
    pass


class StateError(AppError):
    """Операция недопустима в текущем состоянии."""
