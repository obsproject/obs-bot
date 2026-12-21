import asyncio
import logging
import time

from typing import Generator, Tuple

import dateutil.parser
from disnake import Embed, Colour

logger = logging.getLogger(__name__)


class GitHubHelper:
    """Helper for processing github webhooks and API stuff"""

    _commit_colour = 0xFFFFFF
    _skipped_commit_colour = 0x9B9B9B
    _pull_request_colour = 0x366D6
    _issue_colour = 0x2CBE4E
    _discussion_colour = 0x9A66EE
    _ci_failed_colour = 0xD0021B
    _ci_some_failed_colour = 0xF5A623
    _ci_passed_colour = 0x7ED321
    _wiki_colour = 0xF8C8DC

    def __init__(self, session, config, state):
        self.session = session
        self.config = config
        self.state = state

        # internal user cache, gets invalidated on refreshes
        self.user_cache = dict()
        self.user_cache_max_age = 3600 * 24 * 7

    async def get_commit_messages(self, event_body):
        embed_commits = []
        branch = event_body['ref'].split('/', 2)[2]
        project = event_body['repository']['full_name']
        commits = event_body['commits']
        # Ignore temporary branches (e.g. merge queue)
        if branch.startswith('gh-readonly'):
            return embed_commits
        # Ignore everything but master/release branches for main repo
        elif project == 'obsproject/obs-studio' and not (branch == 'master' or branch.startswith('release')):
            return embed_commits
        elif project == 'obsproject/design' and branch != 'main':
            return embed_commits

        for commit in commits:
            author_username = commit['author'].get('username', None)
            author_name = commit['author'].get('name', None)
            timestamp = dateutil.parser.parse(commit['timestamp'])
            commit_message = commit['message'].split('\n')
            embed = Embed(
                title=commit_message[0], colour=Colour(self._commit_colour), url=commit['url'], timestamp=timestamp
            )

            if len(commit_message) > 2:
                commit_body = '\n'.join(commit_message[2:])
                embed.description = commit_body[:4096]

            author = await self.get_author_info(author_username)

            if author:
                if author['name'] and author['name'] != author['login']:
                    author_name = f'{author["name"]} ({author["login"]})'
                else:
                    author_name = author['login']

                embed.set_author(name=author_name, url=author['html_url'], icon_url=author['avatar_url'])
            elif author_name:
                embed.set_author(name=author_name)
            else:
                embed.set_author(name='<No Name>')

            embed.set_footer(text='Commit')
            embed.add_field(name='Repository', value=project, inline=True)
            embed.add_field(name='Branch', value=branch, inline=True)
            embed_commits.append((embed, commit['id']))

        return embed_commits

    async def get_brief_commit_messages(self, event_body, commit_messages):
        embed_commits = []
        if len(commit_messages) > self.config['commit_truncation_limit']:
            branch = event_body['ref'].split('/', 2)[2]
            project = event_body['repository']['full_name']
            head_hash = event_body['after']
            await asyncio.sleep(5)
            prs = await self.get_with_retry(f'https://api.github.com/repos/{project}/commits/{head_hash}/pulls')
            for pr in prs or []:
                if (
                    pr['merged_at']
                    and pr['merge_commit_sha'] == head_hash
                    and pr['base']['ref'] == branch
                    and pr['base']['repo']['full_name'] == project
                ):
                    embed, _ = await self.get_pr_messages(
                        dict(number=pr['number'], pull_request=pr, repository=event_body['repository'])
                    )
                    embed.title = f'Merged {embed.title}'[:256]
                    embed.colour = Colour(self._commit_colour)
                    embed.timestamp = dateutil.parser.parse(pr['merged_at'])
                    embed.set_footer(text='Merged Pull Request')
                    embed.add_field(name='Branch', value=branch, inline=True)
                    return [(embed, head_hash)]

            first_hash = commit_messages[0][1]
            last_hash = commit_messages[-2][1]
            compare_url = f'https://github.com/{project}/compare/{first_hash}^...{last_hash}'
            embed = Embed(
                title=f'Skipped {len(commit_messages) - 1} commits... (click link for diff)',
                colour=Colour(self._skipped_commit_colour),
                url=compare_url,
            )
            embed_commits.append((embed, None))
            commit_messages = commit_messages[-1:]

        for embed, commit_hash in commit_messages:
            embed = embed.copy()
            embed.description = None
            embed_commits.append((embed, commit_hash))

        return embed_commits

    @staticmethod
    def _format_embed(message_body) -> Generator[Tuple[str, str], None, None]:
        sections = message_body.split("###")

        if pre_template := sections[0].strip():
            yield '', pre_template

        for section in sections[1:]:
            name, body = section.partition('\n')[::2]
            # strip trailing and leading newlines/whitespace
            name, body = name.strip(), body.strip()
            if not name or not body or body == '_No response_':
                continue
            # replace checkboxes with emotes
            body = body.replace('- [x]', ':ballot_box_with_check:').replace('- [ ]', ':x:')
            # make sure body does not exceed field length (1024)
            if len(body) >= 1024:
                body = body[:1000] + ' [... message trimmed]'

            yield name, body

    async def get_pr_messages(self, event_body):
        pr_number = event_body['number']
        title = event_body['pull_request']['title']
        timestamp = dateutil.parser.parse(event_body['pull_request']['created_at'])
        embed = Embed(
            title=f'#{pr_number}: {title}',
            colour=Colour(self._pull_request_colour),
            url=event_body['pull_request']['html_url'],
            timestamp=timestamp,
        )

        author_name = event_body['pull_request']['user']['login']
        author = await self.get_author_info(author_name)
        if author and author['name'] and author['name'] != author['login']:
            author_name = f'{author["name"]} ({author["login"]})'

        embed.set_author(
            name=author_name,
            url=event_body['pull_request']['user']['html_url'],
            icon_url=event_body['pull_request']['user']['avatar_url'],
        )
        embed.set_footer(text='Pull Request')
        # create copy without pr body for brief channel
        brief_embed = embed.copy()
        brief_embed.add_field(name='Repository', value=event_body['repository']['full_name'], inline=True)

        if event_body['pull_request']['body']:
            # filter out comments in template
            pr_body = '\n'.join(
                l.strip() for l in event_body['pull_request']['body'].splitlines() if not l.startswith('<!-')
            )
            for name, value in self._format_embed(pr_body):
                if name:
                    embed.add_field(name=name, value=value, inline=False)
                else:
                    embed.description = value

        embed.add_field(name='Repository', value=event_body['repository']['full_name'], inline=True)

        return brief_embed, embed

    async def get_issue_messages(self, event_body):
        issue_number = event_body['issue']['number']
        title = event_body['issue']['title']
        timestamp = dateutil.parser.parse(event_body['issue']['created_at'])
        embed = Embed(
            title=f'#{issue_number}: {title}',
            colour=Colour(self._issue_colour),
            url=event_body['issue']['html_url'],
            timestamp=timestamp,
        )

        author_name = event_body['issue']['user']['login']
        author = await self.get_author_info(author_name)
        if author and author['name'] and author['name'] != author['login']:
            author_name = f'{author["name"]} ({author["login"]})'

        embed.set_author(
            name=author_name,
            url=event_body['issue']['user']['html_url'],
            icon_url=event_body['issue']['user']['avatar_url'],
        )
        embed.set_footer(text='Issue')
        # create copy without description text for brief channel
        brief_embed = embed.copy()
        brief_embed.add_field(name='Repository', value=event_body['repository']['full_name'], inline=True)

        if event_body['issue']['body']:
            # filter out comments
            issue_body = '\n'.join(
                l.strip() for l in event_body['issue']['body'].splitlines() if not l.startswith('<!-')
            )

            for name, value in self._format_embed(issue_body):
                if name:
                    embed.add_field(name=name, value=value, inline=False)
                else:
                    embed.description = value

        embed.add_field(name='Repository', value=event_body['repository']['full_name'], inline=True)

        return brief_embed, embed

    async def get_discussion_messages(self, event_body):
        discussion_number = event_body['discussion']['number']
        title = event_body['discussion']['title']
        category = event_body['discussion']['category']['name']
        timestamp = dateutil.parser.parse(event_body['discussion']['created_at'])
        embed = Embed(
            title=f'#{discussion_number}: {category} - {title}',
            colour=Colour(self._discussion_colour),
            timestamp=timestamp,
            url=event_body['discussion']['html_url'],
        )

        author_name = event_body['discussion']['user']['login']
        author = await self.get_author_info(author_name)
        if author and author['name'] and author['name'] != author['login']:
            author_name = f'{author["name"]} ({author["login"]})'

        embed.set_author(
            name=author_name,
            url=event_body['discussion']['user']['html_url'],
            icon_url=event_body['discussion']['user']['avatar_url'],
        )

        embed.set_footer(text='Discussion')
        embed.add_field(name='Repository', value=event_body['repository']['full_name'], inline=True)
        # create copy without description text for brief channel
        brief_embed = embed.copy()
        event_body['discussion']['body'] = '\n'.join(
            l.strip() for l in event_body['discussion']['body'].splitlines() if not l.startswith('<!-')
        )

        if len(event_body['discussion']['body']) >= 1024:
            embed.description = event_body['discussion']['body'][:1024] + ' [... message trimmed]'
        else:
            embed.description = event_body['discussion']['body']

        return brief_embed, embed

    async def get_wiki_message(self, event_body):
        embed = Embed(colour=Colour(self._wiki_colour))
        embed.set_footer(text='GitHub Wiki Changes')
        # All edits in the response are from a single author
        author_name = event_body['sender']['login']
        author = await self.get_author_info(author_name)
        if author and author['name'] and author['name'] != author['login']:
            author_name = f'{author["name"]} ({author["login"]})'
        embed.set_author(
            name=author_name, url=event_body['sender']['html_url'], icon_url=event_body['sender']['avatar_url']
        )
        embed.add_field(name='Repository', value=event_body['repository']['full_name'])

        body = []
        for page in event_body['pages']:
            diff_url = f'{page["html_url"]}/_compare/{page["sha"]}^...{page["sha"]}'
            page_url = f'{page["html_url"]}/{page["sha"]}'
            body.append(f'**{page["action"]}:** [{page["title"]}]({page_url}) [[diff]({diff_url})]')
        embed.description = '\n'.join(body)
        return embed

    async def get_ci_results(self, event_body):
        check_suite_id = event_body['check_suite']['id']
        # todo allow for different workflows per repo

        # because the github API might not be updated by the time we get the webhook, we 'd want to retry
        # this request a few times before giving up (did I mention the API related to actions is "great"? *sigh*)
        run = None
        for _try in range(1, 6):
            runs = await self.get_with_retry(
                f'https://api.github.com/repos/obsproject/obs-studio/'
                f'actions/workflows/{self.config["workflow_id"]}/runs',
                params=dict(event='push', status='completed', per_page=50, t=int(time.time())),
            )
            # if request + all retries failed, just give up
            if not runs and _try == 5:
                logger.error('Getting GitHub workflow runs failed horribly.')
                return None

            if runs:
                for _run in runs['workflow_runs']:
                    if _run['check_suite_id'] == check_suite_id:
                        run = _run
                        break
            if run:
                break
            # exponential backoff for subsequent tries
            logger.warning(f'Check suite ID wasn\'t in workflow results, retrying in {2**_try} seconds...')
            await asyncio.sleep(2.0**_try)
        else:
            logger.error('Could not find check suite id in workflow runs after 5 retries.')
            return None

        # get some useful metadata from run information
        commit_hash = run['head_sha']
        finished = dateutil.parser.parse(run['updated_at'])
        started = dateutil.parser.parse(run['created_at'])
        delta = (finished - started).seconds
        seconds = delta % 60
        minutes = delta // 60
        repo = run['repository']['full_name']
        branch = run['head_branch']
        web_url = run['html_url']

        jobs = await self.get_with_retry(run['jobs_url'])
        if not jobs:
            logger.error('Getting GitHub workflow run jobs failed.')
            return None
        jobs = jobs['jobs']

        total_jobs = len(jobs)
        failed = sum(i['conclusion'] not in {'success', 'skipped', 'cancelled'} for i in jobs)
        build_success = failed == 0

        if failed == 0:
            colour = self._ci_passed_colour
            reaction_emote = self.config['emotes']['passed']
            build_result = 'succeeded'
            message = [f'All jobs succeeded after {minutes}m{seconds}s']
        elif failed < total_jobs:
            colour = self._ci_some_failed_colour
            reaction_emote = self.config['emotes']['partial']
            build_result = 'partially failed'
            message = [f'{failed} out of {total_jobs} jobs failed after {minutes}m{seconds}s']
        else:
            colour = self._ci_failed_colour
            reaction_emote = self.config['emotes']['failed']
            build_result = 'failed'
            message = [f'All jobs failed after {minutes}m{seconds}s']

        if skipped := [job['name'] for job in jobs if job['conclusion'] == 'cancelled']:
            message.append('\n**Cancelled:**\n- {}'.format('\n- '.join(sorted(skipped))))
        if failed := [job['name'] for job in jobs if job['conclusion'] not in {'success', 'skipped', 'cancelled'}]:
            message.append('\n**Failed:**\n- {}'.format('\n- '.join(sorted(failed))))

        artifacts = await self.get_with_retry(run['artifacts_url'])
        if not artifacts:
            logger.error('Getting GitHub workflow run artifacts failed.')
            return None

        artifacts_entries = []
        for artifact in artifacts['artifacts']:
            # did I mention this API is great?
            artifact['archive_download_url'] = (
                f'https://github.com/obsproject/obs-studio/suites/' f'{check_suite_id}/artifacts/{artifact["id"]}'
            )
            # update nightly build downloads in internal state
            if build_success and branch == 'master':
                if 'macos' in artifact['name']:
                    artifacts_entries.append(f'[{artifact["name"]}]({artifact["archive_download_url"]})')

                    if 'arm64' in artifact['name']:
                        self.state['nightly_macos_m1'] = self.config['artifact_service'].format(artifact['id'])
                    else:
                        self.state['nightly_macos'] = self.config['artifact_service'].format(artifact['id'])
                elif 'windows-x64' in artifact['name']:
                    artifacts_entries.append(f'[{artifact["name"]}]({artifact["archive_download_url"]})')
                    self.state['nightly_windows'] = self.config['artifact_service'].format(artifact['id'])
                elif 'flatpak' in artifact['name']:
                    artifacts_entries.append(f'[{artifact["name"]}]({artifact["archive_download_url"]})')

        embed = Embed(
            title=f'Build {run["run_number"]} {build_result}',
            url=web_url,
            description='\n'.join(message),
            timestamp=finished,
            colour=colour,
        )
        embed.set_author(name='GitHub Actions', icon_url='https://cdn.rodney.io/stuff/obsbot/github_actions.png')
        embed.add_field(name="Project", value=repo, inline=True)
        embed.add_field(name="Branch", value=branch, inline=True)
        # only attach artifact urls if build succeeded
        if build_success:
            embed.add_field(name='Artifacts', inline=False, value=', '.join(artifacts_entries))

        return build_success, embed, (commit_hash, message[0], reaction_emote, web_url)

    async def get_with_retry(self, url, params=None, retries=5, retry_interval=5.0):
        for i in range(retries):
            try:
                async with self.session.get(
                    url, params=params, headers=dict(Authorization=self.config['github_api_auth'])
                ) as r:
                    r.raise_for_status()
                    return await r.json()
            except Exception as e:
                logger.warning(f'Github API request failed with {repr(e)}, retrying in {retry_interval} seconds')
                await asyncio.sleep(retry_interval)

        logger.error('Retries exhausted!')
        return None

    async def get_author_info(self, username):
        if not username:
            return None

        if username in self.user_cache:
            # check if data is stale, if not try refetching
            if (time.time() - self.user_cache[username].get('_timestamp', 0)) > self.user_cache_max_age:
                return self.user_cache[username]

        try:
            async with self.session.get(
                f'https://api.github.com/users/{username}', headers={'Authorization': self.config['github_api_auth']}
            ) as r:
                r.raise_for_status()
                author = await r.json()
                self.user_cache[username] = author
                self.user_cache[username]['_timestamp'] = time.time()
        except Exception as e:
            logger.warning(f'Fetching github userdata failed with {repr(e)}')
            # return potentially stale data if request fails
            return self.user_cache.get(username, None)

        return self.user_cache[username]
