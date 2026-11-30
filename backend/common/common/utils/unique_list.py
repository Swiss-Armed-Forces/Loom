def unique_list[T](items: list[T]) -> list[T]:
    return list(dict.fromkeys(items))
