"""Target of the synthetic evolution run: a primality check that candidates rewrite."""


def is_prime(n: int) -> bool:
    """Tell if ``n`` is prime. This baseline wrongly calls every odd number above 1 prime.

    :param n: number to check.
    :returns: ``True`` if ``n`` is judged prime.
    """
    return n == 2 or (n > 1 and n % 2 == 1)
