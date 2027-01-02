- **2027-01-02** — The data pass reads at most 24 job logs, plus one for each critical-path check
  the report shows, to see how much compiling a test job would repeat on every shard (#688). It used
  to read one log for every long test job, which was hundreds on a large repository. The jobs with
  the largest possible saving go first. The others stay listed with the saving marked as unmeasured,
  except Go jobs, which need their log before they can be judged. The report says how many logs it
  left unread.
