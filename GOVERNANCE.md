# ANOLISA Community Governance Charter · v1.0

[中文版](GOVERNANCE_zh.md)

**Adoption.** The charter takes effect only after a successful vote on the full text, publication of the result and merge into the default branch. See [`GOV-041`](#gov-041).

<a id="anolisa-community-governance"></a>

<a id="1-governance-principles"></a>

## 1. How we work together

<a id="gov-001"></a>

`(GOV-001)` **Open participation and neutrality.** ANOLISA is open and vendor-neutral. Individuals and organizations may report problems, contribute code and join discussions regardless of their Agent framework. Maintainers explain technical choices in public using engineering evidence and user needs. Sensitive security and privacy details stay in confidential channels.

<a id="gov-002"></a>

`(GOV-002)` **Component autonomy and collaboration.** Components manage their day-to-day work. Proposers notify other components and external users affected by a change. Sustained contributions earn responsibility. Code, documentation, tests, reproductions, triage and reviews all count. Authors are responsible for their submissions. Reviewers and maintainers are accountable for their decisions.

<a id="2-community-roles-and-contributor-ladder"></a>

## 2. Roles and responsibilities

<a id="gov-003"></a>

`(GOV-003)` **Community roles.** The table sets out the responsibilities, authority and selection of each community role.

| Role | Authority and responsibilities | How to participate |
| --- | --- | --- |
| Community member | Report problems, submit examples, suggest changes, participate in discussions and object to decisions affecting you. | Anyone can participate. |
| Contributor | Claim tasks, propose changes, explain validation and respond to reviews. | Newcomers may submit work directly. A merged PR or recognized substantive non-code contribution establishes contributor status. |
| Triager or reviewer | Classify and update issues, verify reproductions, conduct initial reviews and help newcomers. | Sustained contributions, nomination by a component maintainer and approval by two maintainers. |
| Component maintainer | Manage the roadmap, issues, PRs, reviews and releases, approve local changes and assess cross-component proposals. | Sustained contributions and reviews, knowledge of the component and release requirements, nomination by a maintainer and consensus of the component and core maintainers. |
| Core maintainer | Set direction, coordinate public protocols and security response, manage review capacity across the repository, decide component transitions and charter amendments, and resolve disputes. | Active component representatives and long-term cross-component maintainers constitute the group. New members need majority approval from current core maintainers. |
| Repository administrator | Apply published decisions to repository settings, record changes and restore settings when needed. Follow [`GOV-028`](#gov-028) through [`GOV-033`](#gov-033) for urgent incidents. | The project lists administrators according to actual repository permissions. |

<a id="gov-004"></a>

`(GOV-004)` **Public rosters and voting rights.** The project publishes the names and responsibilities of triagers, reviewers, maintainers and administrators, including a separate voting roster of core maintainers. Repository administration, code ownership or component maintainership alone does not confer a core vote.

<a id="activity-and-emeritus-status"></a>

<a id="gov-005"></a>

`(GOV-005)` **Stepping back and returning.** Triagers, reviewers and maintainers can step back to emeritus status, retain recognition and leave active review queues. After six months without public community activity, core maintainers may contact a maintainer and move them to emeritus status. A request and brief confirmation allow a return to active service. Votes use the active roster published and verified before voting opens.

<a id="3-collaboration-flow-and-agent-assisted-operations"></a>

## 3. Submitting and reviewing contributions

### Before and after submission

<a id="gov-006"></a>

`(GOV-006)` **Proposing work.** Component maintainers publish roadmaps and open problems. Anyone may propose ideas in issues or Discussions. Automation can assist triage. Maintainers confirm scope and eligibility for claiming.

<a id="gov-007"></a>

`(GOV-007)` **Claiming work.** Contributors may claim and release eligible work. Check claims, direct assignments and open Ready PRs before starting. Drafts alone never reserve work. Closing one leaves independent claims and assignments intact.

<a id="gov-008"></a>

`(GOV-008)` **Submitting a Ready PR.** Keep unfinished work in forks. All authors, including maintainers and people responsible for automated submissions, complete the work, review it themselves and run applicable checks before submitting a Ready PR upstream. Report results and gaps that require upstream validation. Continue review revisions on the same PR.

<a id="gov-009"></a>

`(GOV-009)` **Handling draft PRs.** Upstream does not accept PRs opened or reopened as drafts. A PR already submitted for formal review may temporarily return to Draft for revisions. Formal review pauses and resumes on the same PR when it returns to Ready, preserving the discussion. If it remains a draft beyond the limit, maintainers or automation may explain and close it. Drafts open before activation receive individual notice and a transition period. The [lifecycle specification](https://github.com/agentic-os-org/ANOLISA/blob/main/specs/issue-claim-and-pr-lifecycle.md) defines the time limits, reminders and transition procedure.

<a id="gov-010"></a>

`(GOV-010)` **Accountability for AI assistance.** Authors using AI must understand their changes, disclose tool use under the contribution guide, answer questions and correct mistakes. Reviewers identify concrete gaps and allow clarification. Maintainers verify automated recommendations and decide whether to merge after required checks and code owner reviews.

<a id="gov-011"></a>

`(GOV-011)` **Author protections.** With appropriate permissions, maintainers may assist with CI problems, formatting and mechanical conflicts. A review request alone does not authorize changes to another person's branch. Review fixes must preserve the author's approach and credit.

### What maintainers can decide directly

<a id="gov-012"></a>

`(GOV-012)` **Review priorities.** Component maintainers can publicly adjust submission requirements, validation evidence and review order for their component according to available capacity and backlog. Document the requirements in the contribution guide and apply the same criteria to comparable submissions.

<a id="gov-013"></a>

`(GOV-013)` **Submission limits.** One active core maintainer can adjust an existing concurrent submission limit based on repository-wide review capacity. Before an authorized administrator applies the change, publish the old and new values, reasons, scope, effective time, exemptions and reassessment date. A lower limit applies only to future submissions. It cannot justify closing existing issues or PRs.

<a id="gov-014"></a>

`(GOV-014)` **Duplicate submissions.** Component maintainers can explain and close duplicates with a link to the original discussion or implementation.

<a id="gov-015"></a>

`(GOV-015)` **Handling incomplete submissions.** Component maintainers follow these steps for clearly incomplete work, missing required validation or repeated failure to address a specific problem.

<a id="gov-015-1"></a>

`(GOV-015-1)` **Requesting more information.** Identify the specific problems and missing evidence and invite the author to respond. Pause review if necessary.
<a id="gov-015-2"></a>

`(GOV-015-2)` **When to close.** Component maintainers may close a submission if it still fails the published requirements after the author has had a reasonable opportunity to respond.
<a id="gov-015-3"></a>

`(GOV-015-3)` **Explaining closure.** State the grounds for closure. If multiple rounds of review have stalled, cite earlier findings and explain what remains missing.

<a id="gov-016"></a>

`(GOV-016)` **Assessing quality.** Frequency, AI use or silence alone cannot establish poor quality. Follow [`GOV-020`](#gov-020) and [`GOV-021`](#gov-021) for unanswered review findings.

<a id="gov-017"></a>

`(GOV-017)` **Requesting reconsideration.** Anyone affected can request reconsideration in the original thread or public decision record. A maintainer uninvolved in the original decision hears both sides, publishes the outcome and corrects mistakes, reopening submissions or restoring settings when appropriate. If no suitable reviewer is available or the dispute spans components, ask the core maintainers to arrange independent review. Use confidential channels for private or security-sensitive evidence.

<a id="service-expectations"></a>

### When progress stalls

<a id="gov-018"></a>

`(GOV-018)` **Initial response.** Maintainers aim to respond to new issues and Ready PRs within **five business days**.

<a id="gov-019"></a>

`(GOV-019)` **Releasing inactive claims.** After seven calendar days without visible progress, maintainers may check in. Release for inactivity requires 14 calendar days since the latest claim, assignment or progress update and at least seven calendar days since any subsequent check-in. Use `/unclaim` for bot-recorded claims. For direct assignments, a maintainer removes the assignee and updates labels.

<a id="gov-020"></a>

`(GOV-020)` **Following up on review findings.** Silence does not imply abandonment. Under the PR lifecycle, count calendar days from the later of the relevant review and the author's latest commit. Qualifying author activity restarts the clock. Maintainers can check in from day 7.

<a id="gov-021"></a>

`(GOV-021)` **Taking over outstanding fixes.** From day 14, maintainers may append review fixes to a writable branch when the approach is accepted, preserving existing commits. For a branch that rejects writes, work normally continues in a separate PR only from day 28. Explicit author consent permits earlier handover. Maintainers stop taking over when the author substantively resumes work. The [lifecycle specification](https://github.com/agentic-os-org/ANOLISA/blob/main/specs/issue-claim-and-pr-lifecycle.md) explains timing, permissions and recovery.

<a id="4-decision-making-process"></a>

## 4. Who decides and when to consult

<a id="gov-022"></a>

`(GOV-022)` **Limits of routine authority.** Routine management under [`GOV-012`](#gov-012) through [`GOV-017`](#gov-017) can proceed without a separate RFC for each decision. Changes to participation eligibility, approval or reconsideration authority, repository-wide merge requirements or measures that effectively stop submissions require L3. Changing a number or editing a guide cannot bypass these requirements. Routine authority does not permit mass closure of existing contributions. The specific draft transition in [`GOV-009`](#gov-009) still applies.

<a id="gov-023"></a>

`(GOV-023)` **Decision tiers and approvals.** The following table sets the consultation and approval requirements for each decision tier.

| Scope | Proposal | Decision |
| --- | --- | --- |
| L1 · Routine component changes | Issue and PR, no uniform minimum comment period | At least one relevant component maintainer approves. |
| L2 · Cross-component changes, public interfaces or configuration formats | Discussion or design PR, at least three business days for comments | All affected component maintainers reach consensus. |
| L3 · Project governance, component admission, graduation or retirement, charter amendments, licensing or security policy | Public RFC Discussion, at least five business days for comments | At least two thirds of all active core maintainers explicitly approve. |

<a id="gov-024"></a>

`(GOV-024)` **Public protocol changes.** Changes to a public protocol the project commits to support follow L2. Proposers explain the impact, compatibility and necessary migration steps and obtain consensus from all affected component maintainers before implementation.

<a id="gov-025"></a>

`(GOV-025)` **Opening consultation.** Proposers identify the tier by impact and notify affected maintainers. L2 and L3 proposals must include the full text, comment dates, time zone and business calendar. The first full business day after publication starts the comment period.

<a id="gov-026"></a>

`(GOV-026)` **Objections and renewed consultation.** Anyone may raise concerns. Proposers explain their disposition. Material changes to authority, scope or compatibility commitments reopen consultation on affected sections. Disputed L1 and L2 decisions can go to the core maintainers for mediation or a vote.

<a id="gov-027"></a>

`(GOV-027)` **L3 voting and counting.** After L3 consultation, the proposer publishes the final text, verified active core roster, voting period and vote counter. Each person has one vote. Their last explicit vote before the deadline counts. Approval requires at least two thirds of the full roster, rounded up. Abstentions and non-voters remain in the denominator. Reactions do not count. The counter publishes individual votes, totals and effective arrangements. If the vote fails, existing rules continue.

## 5. Responding to urgent incidents

<a id="gov-028"></a>

`(GOV-028)` **Emergency action.** When an incident seriously disrupts project operations and waiting for a routine decision would make the impact worse, one repository administrator may act within their existing permissions. Take only the minimum temporary, reversible steps needed to contain the impact. First record the original settings, restoration procedure, responsible person and deadline. The 24- and 72-hour deadlines run from activation, including weekends and holidays. Disclose only non-sensitive information about security or privacy matters.

<a id="gov-029"></a>

`(GOV-029)` **Independent confirmation.** Within 24 hours, publish the reasons, impact and restoration plan. A core maintainer uninvolved in the original decision must confirm continued need. Restore immediately on rejection or at the deadline without confirmation.

<a id="gov-030"></a>

`(GOV-030)` **Requesting an extension.** Within 72 hours, continued enforcement requires a public long-term proposal and approval from two core maintainers uninvolved in the original decision. The first reviewer can count. Otherwise restore at the deadline.

<a id="gov-031"></a>

`(GOV-031)` **Extension and restoration deadlines.** A temporary measure may be extended once without broadening or tightening restrictions. Use [`GOV-023`](#gov-023) to classify the long-term proposal. The decision deadline is the end of the second business day after the minimum comment period. If no minimum applies, count two full business days after publication of the long-term proposal. Restore if approval is missing at that deadline. If approved on time, the temporary measure may continue until the transition. Switch by the end of the first business day after approval or restore. Restore immediately when the problem ends or the proposal is withdrawn or rejected. Restarting a measure, extending debate or relabeling it as routine management cannot extend emergency authority.

<a id="gov-032"></a>

`(GOV-032)` **Limits of emergency authority.** This authority excludes mass closure of existing contributions, changes to others' branches or attribution, permanent bans, weaker merge requirements and changes to voting rules.

<a id="gov-033"></a>

`(GOV-033)` **Reconsideration and public reporting.** Anyone affected can request review under [`GOV-017`](#gov-017). The administrator publishes the outcome.

<a id="5-component-and-ecosystem-lifecycle"></a>

## 6. Components and independent extensions

<a id="gov-034"></a>

`(GOV-034)` **Component admission.** New components enter incubation through L3 approval and the onboarding requirements, including an owner, buildable code, checks and basic documentation.

<a id="gov-035"></a>

`(GOV-035)` **Component graduation.** Bilingual documentation, verifiable releases or preview installation, tests and an active team qualify a component for L3 graduation.

<a id="gov-036"></a>

`(GOV-036)` **Component retirement.** When a component is replaced or no longer maintained, retirement requires an L3 decision and advance migration notice. Retired components leave default builds and normal navigation.

<a id="gov-037"></a>

`(GOV-037)` **Independent extensions.** Developers may maintain and publish extensions independently. Relevant maintainers verify compatibility, tests and documentation for inclusion in the repository, catalog or distribution channels. ANOLISA owns its integration, release and compatibility commitments.

<a id="6-legal-code-of-conduct-and-amendments"></a>

## 7. Contribution terms, conduct and security

<a id="gov-038"></a>

`(GOV-038)` **Licensing and sign-off.** The [Apache License 2.0](https://github.com/agentic-os-org/ANOLISA/blob/main/LICENSE) covers all contributions. Each commit requires a Developer Certificate of Origin (DCO) `Signed-off-by` trailer using the contributor's own Git identity.

<a id="gov-039"></a>

`(GOV-039)` **Community conduct.** The [Code of Conduct](https://github.com/agentic-os-org/ANOLISA/blob/main/CODE_OF_CONDUCT.md) covers all community activities.

<a id="gov-040"></a>

`(GOV-040)` **Reporting vulnerabilities.** Report vulnerabilities privately under the [security policy](https://github.com/agentic-os-org/ANOLISA/blob/main/SECURITY.md).

## 8. Amendments and effective date

<a id="gov-041"></a>

`(GOV-041)` **Initial adoption and transition.** After a successful initial vote on the full charter, **v1.0** takes effect at the later of publication of the result and merge of the approved English and Chinese texts into the default branch. New comment periods apply to subsequent proposals. Ongoing discussions retain their original procedures. Disputes over past decisions receive separate review.

<a id="gov-042"></a>

`(GOV-042)` **Charter and implementation.** This charter defines authority and responsibilities. Guides and automation implement the procedures. The charter prevails in a conflict.

<a id="gov-043"></a>

`(GOV-043)` **Charter amendments.** Substantive amendments follow L3 and keep both languages aligned. Equivalent translation fixes, typos and link corrections can follow ordinary documentation review. Resolve any dispute about a change in meaning publicly before selecting the procedure.

<a id="gov-044"></a>

`(GOV-044)` **Revision history.** The project records the change, rationale, decision link, effective time and transition. Charter versions, software releases and historical event identifiers have separate numbering.

<a id="gov-045"></a>

`(GOV-045)` **Provision numbering.** Main provisions use a single sequence starting at `GOV-001`. A complete paragraph, table or closely related list normally shares one identifier. Rules within a provision that need separate citations may use one level of suffixes, as in [`GOV-015-2`](#gov-015-2). Both languages share identifiers. New main provisions take the next number above the highest ever issued. New subprovisions take the next suffix under their parent. Moving or revising a provision preserves its identifier. Retain retired identifiers, record their retirement version and never reuse them.

<a id="gov-046"></a>

`(GOV-046)` **Forming the first core maintainer group.** The project initiator nominates the first core maintainers, publishes the names and reasons for each nomination, and invites community feedback. Each nominee must agree to serve. Once the maintainers of each active component confirm the initial roster and adoption procedure, the initiator publishes the result. Resolve any disputes over the roster or procedure before voting opens. The first core maintainers review and vote on the full charter. Once the charter takes effect, its rules govern appointments, departures and changes in responsibilities. The initial nomination procedure then expires.
