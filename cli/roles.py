"""Canonical Sonador ACL role definitions.

Defines the named roles used in validation and test planning (sonador#55, sonador#64).
Each role maps to a bundle of ACL permission flags that should be asserted in both the
functional test suite and the validation plan document.

The 'resource' and 'duration' fields are omitted — callers supply those when creating
a concrete policy.

Roles
-----
ROLE_ADMIN
    Full access: can query, upload, view, modify, remove, manage comments, manage
    ACL policies, and create/manage worklists.  Represents a system administrator
    or superuser.

ROLE_REVIEWER
    Read + comment + worklist access.  Represents a radiologist or clinical reviewer
    who needs to view images, annotate with comments, and work through worklists but
    should not modify or delete imaging data.

ROLE_TECHNICIAN
    Upload + query + view.  Represents a PACS technician or imaging uploader who
    stages data to the server but does not need comment or ACL management rights.

ROLE_REFERRING
    Read-only + comment read.  Represents an external referring physician or
    read-only stakeholder who may view images and read annotations but must not
    create, modify, or delete anything.

Usage
-----
    from cli.roles import ROLE_REVIEWER

    testacl = iserver.admin_create_acl(group, {
        **ROLE_REVIEWER,
        'resource': 'study=%s' % study.pk,
        'duration': 1,
    })
"""


ROLE_ADMIN = {
    'query': True,
    'upload': True,
    'view': True,
    'modify': True,
    'remove': True,
    'comment_edit': True,
    'comment_view': True,
    'acl': True,
    'worklist': True,
}

ROLE_REVIEWER = {
    'query': True,
    'upload': False,
    'view': True,
    'modify': False,
    'remove': False,
    'comment_edit': True,
    'comment_view': True,
    'acl': False,
    'worklist': True,
}

ROLE_TECHNICIAN = {
    'query': True,
    'upload': True,
    'view': True,
    'modify': False,
    'remove': False,
    'comment_edit': False,
    'comment_view': False,
    'acl': False,
    'worklist': False,
}

ROLE_REFERRING = {
    'query': False,
    'upload': False,
    'view': True,
    'modify': False,
    'remove': False,
    'comment_edit': False,
    'comment_view': True,
    'acl': False,
    'worklist': False,
}

# Ordered list of all roles for matrix generation
ALL_ROLES = [
    ('admin', ROLE_ADMIN),
    ('reviewer', ROLE_REVIEWER),
    ('technician', ROLE_TECHNICIAN),
    ('referring', ROLE_REFERRING),
]

# Permissions that are meaningful to assert per resource type.
# 'upload' and 'query' are server-level operations; the rest apply to resources.
RESOURCE_PERMISSIONS = ('view', 'modify', 'remove', 'comment_edit', 'comment_view')
SERVER_PERMISSIONS = ('upload', 'query')

# Resource types available for per-resource policy testing
RESOURCE_TYPES = ('series', 'study', 'patient')
