"""Mirror the already verified OCI graph to the private production package."""
import json
import os
import re
import subprocess
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, build_opener, HTTPRedirectHandler, ProxyHandler

PUBLIC = 'ghcr.io/bravesail/shirobako'
PRIVATE = 'ghcr.io/bravesail/shirobako-deploy'
PACKAGE_API = 'users/BraveSail/packages/container/shirobako-deploy'
SHA = re.compile(r'[0-9a-f]{40}')
DIGEST = re.compile(r'sha256:[0-9a-f]{64}')


def verify_package(meta, pinned_id):
    identity = meta.get('id')
    if (meta.get('visibility') != 'private' or meta.get('name') != 'shirobako-deploy'
            or type(identity) is not int or identity <= 0 or (pinned_id is not None and identity != pinned_id)):
        raise ValueError('Expected the verified private deployment package')
    repo = meta.get('repository')
    if repo is not None and (not isinstance(repo, dict) or repo.get('full_name') != 'BraveSail/shirobako'):
        raise ValueError('Deployment package linked to another repository')
    return identity


def metadata(pinned_id=None, allow_absent=False):
    result = subprocess.run(['gh','api',PACKAGE_API],text=True,capture_output=True,timeout=20,check=False)
    if result.returncode:
        if allow_absent and pinned_id is None and '(HTTP 404)' in result.stderr:
            return None
        raise ValueError('Could not verify private package metadata')
    return verify_package(json.loads(result.stdout), pinned_id)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def require_anonymous_denial(suffix):
    opener = build_opener(ProxyHandler({}), NoRedirect())
    scope = urlencode({'service':'ghcr.io','scope':'repository:bravesail/shirobako-deploy:pull'})
    try:
        with opener.open('https://ghcr.io/token?'+scope, timeout=12) as res:
            bearer = json.load(res)['token']
        request = Request('https://ghcr.io/v2/bravesail/shirobako-deploy/'+suffix, headers={
            'Authorization':'Bearer '+bearer, 'Accept':'application/vnd.oci.image.index.v1+json'})
        with opener.open(request, timeout=12):
            raise ValueError('Anonymously accessible deployment package')
    except HTTPError as error:
        if error.code not in (401,403,404):
            raise ValueError('Could not prove package privacy') from None


def publish(sha, digest, head, copy):
    if not SHA.fullmatch(sha) or not DIGEST.fullmatch(digest):
        raise ValueError('A full commit and verified index digest are required')
    target = f'{PRIVATE}:sha-{sha}'
    previous = head(target)
    if previous is None:
        copy(f'{PUBLIC}@{digest}', target)
    elif previous != digest:
        raise ValueError('The private immutable tag already points to a different index')
    if head(target) != digest:
        raise ValueError('The authenticated private package did not return the same index')


def manifest_head(ref):
    cmd = subprocess.run(['regctl','manifest','head',ref,'--require-digest'], text=True,
                         capture_output=True, check=False,timeout=25)
    if cmd.returncode:
        if f'failed to request manifest head {ref}: request failed: not found [http 404]' in cmd.stderr:
            return None
        raise ValueError('Private registry HEAD failed')
    return cmd.stdout.strip()


def main():
    from publish_image import verified_digest

    sha = os.environ['GITHUB_SHA']
    tip = subprocess.check_output(['git','rev-parse','HEAD'], text=True,timeout=8).strip()
    if (os.environ['GITHUB_REPOSITORY'] != 'BraveSail/shirobako' or os.environ['GITHUB_REF'] != 'refs/heads/main'
            or not SHA.fullmatch(sha) or sha != tip or os.environ['GITHUB_EVENT_NAME'] not in ('push','workflow_dispatch')):
        raise ValueError('Not the current tested main release')
    if subprocess.check_output(['gh','api',f'repos/BraveSail/shirobako/commits/{sha}','--jq',
                                '.commit.verification.verified'], text=True,timeout=20).strip() != 'true':
        raise ValueError('GitHub did not verify the deployment source commit')
    if subprocess.check_output(['gh','api','repos/BraveSail/shirobako/git/ref/heads/main','--jq','.object.sha'],
                               text=True,timeout=20).strip() != sha:
        raise ValueError('A newer main revision superseded this private release')
    pinned_id = int(os.environ['DEPLOY_PACKAGE_ID']) if os.environ.get('DEPLOY_PACKAGE_ID') else None
    existing = metadata(pinned_id, allow_absent=True)
    require_anonymous_denial('tags/list')
    digest = verified_digest(sha, release=True)

    def head(ref):
        if existing is None and not first_copy:
            return None
        return manifest_head(ref)

    first_copy = False

    def copy(source, target):
        nonlocal first_copy
        subprocess.run(['regctl','image','copy',source,target], check=True,timeout=400)
        first_copy = True

    publish(sha,digest,head,copy)
    identity = metadata(pinned_id)
    require_anonymous_denial('manifests/'+digest)
    print(f'Private deployment package {identity}: {PRIVATE}@{digest}',flush=True)


if __name__ == '__main__':
    main()
