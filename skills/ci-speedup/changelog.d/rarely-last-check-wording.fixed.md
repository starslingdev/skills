- **2027-01-02** — A check that rarely finishes last is no longer called cost only (#688). The report
  used to say a slower check ran at the same time, which is wrong when the later check waits for
  this one through `needs:`. It now says that another check usually finishes later, and that
  speeding this one up still helps if that check waits for it.
