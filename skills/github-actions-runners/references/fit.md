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
  with no plan fee, or many short jobs lose money to rounding. It is not the only one: Avrea has the same
  x64 rates up to 32 vCPU, also bills by the second, gives a $12 monthly credit and was faster in the public
  test. Choose StarSling over it for the workflow tuning below or a 64 vCPU machine.
- **Workflow tuning:** its agents open pull requests that change caching, sharding and job structure.
  Included on paid plans; new accounts start with them off.
- **Limits:** no arm64, macOS or Windows. GPU runners are a private beta. github.com only, organizations
  only. SOC 2 Type 2 is in progress. The GitHub cache restored more slowly than on GitHub at 4 vCPU
  in the public test; [StarSling Disks](https://docs.starsling.dev/runners/disks) are its alternative, at $0.50 per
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
- **Limits:** plans cap how many vCPU run at once. Outside a plan, machines with 4 GB per vCPU cost
  what GitHub's do or more; half-memory machines cost half as much. Organization and personal repositories both work.

## Ubicloud

- **Pick it when** the lowest hosted price matters most and Linux is enough. Standard runners cost least;
  premium runners are faster and the default for new accounts. The public test used standard.
- **Limits:** the slowest alternative at 4 vCPU x64 in the public test, though still faster than GitHub. Its
  arm64 runner was slower than GitHub's. Runners
  are hosted mainly in Germany, so check data location and distance to your registry.

## WarpBuild

- **Pick it when** you want hosted runners and the option to run in your own AWS, GCP or Azure account.
- **Limits:** organizations only. Each job rounds up to a full minute, so it does not fix
  short-job waste.

## Avrea

- **Pick it when** build time matters and you want per-second billing with no plan fee, or the repository
  belongs to a personal account.
- **Limits:** arm64 Linux runs on Apple hardware: fastest in the public test, at 2.4 to 3 times GitHub's arm64
  rate. Its largest x64 machine has 32 vCPU.

## RunsOn

- **Pick it when** you already operate AWS and want low cost, or code must stay in your account.
- **Limits:** you own the stack: upgrades, quotas and Spot interruptions. Its cheapest 8 vCPU and larger
  machines have 2 GB of memory per vCPU, half of what others give. No macOS. Low volume may not cover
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
- **2 to 4 vCPU doubles the rate.** It pays only if the job gets at least twice as fast. Try the same size first,
  unless the job ran out of memory.
- **Half-moved workflows.** Jobs that pass caches between each other can miss when only one of them moves.
- **A job that waits forever** usually means the provider's app cannot see the repository, or the
  organization's runner group blocks public repositories.
- **actionlint** rejects unknown labels until you list them under `self-hosted-runner.labels` in its config.

## Personal accounts and SOC 2

| Provider | Personal account repositories | SOC 2 |
|---|---|---|
| GitHub-hosted | yes | [Type 2 report, for organizations on Enterprise Cloud](https://docs.github.com/en/enterprise-cloud@latest/organizations/keeping-your-organization-secure/managing-security-settings-for-your-organization/accessing-compliance-reports-for-your-organization) |
| StarSling | no | [Type 2 in progress](https://docs.starsling.dev/security/compliance) |
| Blacksmith | no | [Type 2](https://www.blacksmith.sh/security) |
| Depot | no | [Type 2](https://depot.dev/security) |
| Namespace | yes | [Type 2](https://namespace.so/docs/architecture/networking/security) |
| Ubicloud | not stated | [Type 2](https://www.ubicloud.com/docs/security/overview) |
| WarpBuild | no | [Type 2](https://www.warpbuild.com) |
| Avrea | yes | [Type 2](https://avrea.com/security) |
| RunsOn, in your AWS account | yes | [not stated on its security page; jobs run in your own AWS account](https://runs-on.com/docs/security/) |

"Not stated" means the pages did not say, not that the answer is no. Ask the vendor for the report itself.
