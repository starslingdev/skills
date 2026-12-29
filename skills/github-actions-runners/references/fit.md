# Where each runner fits

Read on December 29, 2026 from the pages linked in [providers.json](providers.json) unless a link says
otherwise. StarSling publishes this file. "Not stated" means the provider's pages did not say; ask the
provider before relying on it.

## GitHub-hosted

- **Pick it when** the repository is public, the bill fits the included usage, or no new vendor is allowed.
- **Larger runners** need a Team or Enterprise Cloud plan and are billed even in public repositories. An
  organization owner creates them and chooses the label. They support static IPs and Azure private
  networking on Linux and Windows.
- **Limits:** every job rounds up to a full minute. It was the slowest ranked x64 option at 4 vCPU in the public test.

## StarSling

- **Pick it when** the jobs are x64 Ubuntu in an organization's repositories, you want a faster processor
  with no plan fee, or many short jobs lose money to rounding.
- **Workflow tuning:** its agents open pull requests that change caching, sharding and job structure.
  Included on paid plans; new accounts start with them off.
- **Limits:** no arm64, macOS or Windows. GPU runners are a private beta. github.com only, organizations
  only. SOC 2 Type 2 is in progress. The GitHub cache restored more slowly than on GitHub in the public
  test; [StarSling Disks](https://docs.starsling.dev/runners/disks) are its alternative, at $0.50 per
  GB-month.
- **Free use:** $8 of compute in the first month, once.

## Blacksmith

- **Pick it when** you want one vendor for Linux x64, arm64 and macOS with a monthly free allowance. Jobs
  that can wait cost 40% less with
  [flex scheduling](https://docs.blacksmith.sh/blacksmith-runners/flex-scheduling).
- **Limits:** organizations only. Windows is a public beta. How it rounds short jobs is not stated. Docker
  layer caching and sticky disks are $0.50 per GB-month.

## Depot

- **Pick it when** Docker image builds dominate, or you want its remote builders and cache with the runners.
- **Limits:** no result in the public test. Organizations only for its GitHub Actions runners. The plan fee is $20 a month for one user or
  $200 for a team. Its list of runner types has no Ubuntu 26.04 label.

## Namespace

- **Pick it when** build time matters most, or you need arm64, macOS or Windows and use enough for a plan.
- **Limits:** plans cap how many vCPU run at once. Rates outside a plan match or exceed GitHub's.

## Ubicloud

- **Pick it when** the lowest hosted price matters most and Linux is enough. Standard runners cost least;
  premium runners are faster and the default for new accounts.
- **Limits:** the slowest alternative in our list at 4 vCPU in the public test, though still faster than GitHub. Runners
  are hosted mainly in Germany, so check data location and distance to your registry.

## WarpBuild

- **Pick it when** you want hosted runners and the option to run in your own AWS, GCP or Azure account.
- **Limits:** each job rounds up to a full minute, so it does not fix short-job waste.

## Avrea

- **Pick it when** build time matters and you want per-second billing with no plan fee, or the repository
  belongs to a personal account.
- **Limits:** arm64 Linux runs on Apple hardware and costs more than others' server arm64.

## RunsOn

- **Pick it when** you already operate AWS and want low cost, or code must stay in your account.
- **Limits:** you own the stack: upgrades, quotas and Spot interruptions. No macOS. Low volume may not cover
  the license and the control plane.

## Running your own

[Actions Runner Controller](https://docs.github.com/en/actions/concepts/runners/actions-runner-controller)
runs jobs on your Kubernetes cluster. GitHub does not charge for self-hosted runner minutes. You pay for the
machines, idle capacity, image updates and on-call time.

- **Pick it when** you need special hardware, private networking, or have a platform team and steady load.
- **Never** let forks of a public repository run on a machine that survives the job.
  [GitHub advises](https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/manage-access)
  self-hosted runners for private repositories only.

## Traps when moving

- **`ubuntu-latest` is Ubuntu 26.04** since GitHub's
  [October and November 2026 rollout](https://github.blog/changelog/2026-09-17-ubuntu-26-generally-available-and-latest-migration).
  Keep the OS version the same while you change provider, or you will not know which one broke the job.
- **2 to 4 vCPU doubles the rate.** It pays only if the job gets at least twice as fast. Try the same size first.
- **Half-moved workflows.** Jobs that pass caches between each other can miss when only one of them moves.
- **A job that waits forever** usually means the provider's app cannot see the repository, or the
  organization's runner group blocks public repositories.
- **actionlint** rejects unknown labels until you list them under `self-hosted-runner.labels` in its config.
