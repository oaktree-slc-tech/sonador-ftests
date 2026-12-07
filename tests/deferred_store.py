'''	The store of a fault-test deployment (oak-tree/medical-imaging/sonador-ftests#5), whatever its kind:
	the names the storage plugin gives objects, presence that is only absence on a definite not-found
	answer, writes, a second container, retention, the configuration that points the instances at a
	store, and the request paths the store proxy can hold.

	`store` in the deployment description:

	    {"kind": "s3" | "azure" | "gcs",
	     "plugin": "orthanc-s3" | "orthanc-team",           # orthanc-s3 names objects by bare UUID
	     "root": "", "structure": "flat" | "legacy",         # Orthanc Team naming (RootPath, StorageStructure)
	     "encryption": false,
	     "bucket": "...",                                    # bucket or container
	     s3:    "endpoint", "access_key", "secret_key", optional "region"
	     azure: "connection_string", optional "path_prefix" (the account in an emulator's paths, "/devstoreaccount1")
	     gcs:   "endpoint" (the JSON API of an emulator that needs no credentials)
	     "proxy": {...}, "admin": {...}}

	Requests are told apart by the client library's user agent: the Sonador plugin's providers use the
	Python SDKs (`provider_agent`), the storage plugins their native SDKs.
'''
import json
from urllib.parse import quote

from tests.deferred_harness import NotDescribed


TYPE_DICOM, TYPE_DICOM_AS_JSON, TYPE_DICOM_UNTIL_PIXEL_DATA = 1, 2, 3
SECTIONS = {('s3', 'orthanc-s3'): 'S3', ('s3', 'orthanc-team'): 'AwsS3Storage', ('azure', 'orthanc-team'): 'AzureBlobStorage',
	('gcs', 'orthanc-team'): 'GoogleCloudStorage'}


def object_name(uuid, filetype, plugin='orthanc-s3', root='', structure='flat', encryption=False):
	'''	The name a storage plugin gives the object of an attachment
	'''
	if plugin == 'orthanc-s3':
		return uuid
	prefix = (root.strip('/') + '/') if root and root.strip('/') else ''
	if structure == 'legacy':
		return '%s%s/%s/%s' % (prefix, uuid[0:2], uuid[2:4], uuid)
	extension = {TYPE_DICOM: '.dcm', TYPE_DICOM_AS_JSON: '.json', TYPE_DICOM_UNTIL_PIXEL_DATA: '.dcm.head'}.get(filetype, '.unk')
	return prefix + uuid + extension + ('.enc' if encryption else '')


class Store(object):
	provider_agent = None           # the user-agent marker of the Sonador plugin's provider requests

	def __init__(self, spec):
		self.spec = spec
		self.kind, self.plugin = spec['kind'], spec.get('plugin', 'orthanc-s3' if spec['kind'] == 's3' else 'orthanc-team')
		self.bucket = spec['bucket']
		self.section = SECTIONS.get((self.kind, self.plugin))
		if self.section is None:
			raise NotDescribed('no storage plugin %s for a %s store' % (self.plugin, self.kind))

	def name(self, uuid, filetype=TYPE_DICOM):
		return object_name(uuid, filetype, self.plugin, self.spec.get('root', ''), self.spec.get('structure', 'flat'),
			bool(self.spec.get('encryption')))

	# Configuration of the instances

	@property
	def bucket_key(self):
		return {'S3': 's3_bucket', 'AzureBlobStorage': 'ContainerName'}.get(self.section, 'BucketName')

	def point_at(self, bucket):
		'''	A configuration change that points an instance at another bucket or container
		'''
		return lambda c: c[self.section].update({self.bucket_key: bucket})

	def changes(self, other):
		'''	(label, change) for each change of the store's identity a deployment of this plugin allows: the
			bucket, and for Orthanc Team plugins the root path and the naming structure
		'''
		out = [('bucket', self.point_at(other))]
		if self.plugin == 'orthanc-team':
			out.append(('root path', lambda c: c[self.section].update({'RootPath': 'ftests-other'})))
			structure = 'legacy' if self.spec.get('structure', 'flat') == 'flat' else 'flat'
			out.append(('naming', lambda c: c[self.section].update({'StorageStructure': structure})))
		return out

	# Request paths, for the proxy's modes (a space is `+`)

	def write_token(self, bucket=None):
		raise NotImplementedError

	def delete_token(self, name, bucket=None):
		raise NotImplementedError

	def list_token(self, bucket=None):
		raise NotImplementedError

	def write_line(self, bucket=None):
		'''	The start of the request line of an object write, as the proxy log records it
		'''
		return self.write_token(bucket).replace('+', ' ')

	def retained_copies(self, name, bucket=None, content=None):
		'''	The copies of a removed object that the store keeps with their data: noncurrent versions or
			soft-deleted blobs. A delete marker holds no data and is not a copy. With `content`, only a
			copy whose data is those bytes counts (where the store can read a kept copy back)
		'''
		raise NotImplementedError

	def hold_native_deletes(self, names):
		'''	The tokens that hold the storage plugin's removal of these objects, not the provider's
		'''
		return ['%s&!%s' % (self.delete_token(n), self.provider_agent) for n in names]


class S3Store(Store):
	provider_agent = 'Boto3'

	def client(self):
		import boto3
		from botocore.config import Config
		return boto3.client('s3', endpoint_url=self.spec['endpoint'], aws_access_key_id=self.spec['access_key'],
			aws_secret_access_key=self.spec['secret_key'], region_name=self.spec.get('region', 'us-east-1'),
			config=Config(s3={'addressing_style': 'path'}, retries={'max_attempts': 1}))

	def present(self, name, bucket=None):
		from tests.tests_deferred_deletion import object_present
		return object_present(self.client(), bucket or self.bucket, name)

	def put(self, name, body, bucket=None):
		self.client().put_object(Bucket=bucket or self.bucket, Key=name, Body=body)

	def create(self, bucket):
		import botocore.exceptions
		try:
			self.client().create_bucket(Bucket=bucket)
		except botocore.exceptions.ClientError as err:
			if err.response.get('Error', {}).get('Code') not in ('BucketAlreadyOwnedByYou', 'BucketAlreadyExists'):
				raise

	def copy(self, names, bucket):
		s3 = self.client()
		for n in names:
			s3.copy_object(Bucket=bucket, Key=n, CopySource={'Bucket': self.bucket, 'Key': n})

	def enable_retention(self, bucket):
		self.client().put_bucket_versioning(Bucket=bucket, VersioningConfiguration={'Status': 'Enabled'})
		return 'versioning'

	def retained_copies(self, name, bucket=None, content=None):
		s3, bucket = self.client(), bucket or self.bucket
		versions = [v for v in s3.list_object_versions(Bucket=bucket, Prefix=name).get('Versions', []) if v['Key'] == name]
		if content is None:
			return len(versions)
		return len([v for v in versions
			if s3.get_object(Bucket=bucket, Key=name, VersionId=v['VersionId'])['Body'].read() == content])

	def write_token(self, bucket=None):
		return 'PUT+/%s/' % (bucket or self.bucket)

	def delete_token(self, name, bucket=None):
		return 'DELETE+/%s/%s' % (bucket or self.bucket, name)

	def list_token(self, bucket=None):
		return 'GET+/%s?list-type' % (bucket or self.bucket)


class AzureStore(Store):
	provider_agent = 'azsdk-python'

	def service(self):
		from azure.storage.blob import BlobServiceClient
		return BlobServiceClient.from_connection_string(self.spec['connection_string'])

	def present(self, name, bucket=None):
		from azure.core.exceptions import ResourceNotFoundError
		try:
			self.service().get_blob_client(bucket or self.bucket, name).get_blob_properties()
			return True
		except ResourceNotFoundError:
			return False

	def put(self, name, body, bucket=None):
		self.service().get_blob_client(bucket or self.bucket, name).upload_blob(body, overwrite=True)

	def create(self, bucket):
		from azure.core.exceptions import ResourceExistsError
		try:
			self.service().create_container(bucket)
		except ResourceExistsError:
			pass

	def copy(self, names, bucket):
		service = self.service()
		for n in names:
			data = service.get_blob_client(self.bucket, n).download_blob().readall()
			service.get_blob_client(bucket, n).upload_blob(data, overwrite=True)

	def enable_retention(self, bucket):
		'''	Blob soft delete is a setting of the account; an emulator that does not keep it cannot run the case
		'''
		from azure.storage.blob import RetentionPolicy
		service = self.service()
		try:
			service.set_service_properties(delete_retention_policy=RetentionPolicy(enabled=True, days=1))
			kept = service.get_service_properties().get('delete_retention_policy')
		except Exception as err:
			raise NotDescribed('the Azure store does not accept a soft-delete policy: %s' % err)
		if not kept or not getattr(kept, 'enabled', False):
			raise NotDescribed('the Azure store does not keep a soft-delete policy (an emulator without soft delete)')
		# The policy alone is not retention: a removed blob has to be kept
		probe = 'ftests-retention-probe'
		blob = service.get_blob_client(bucket, probe)
		blob.upload_blob(b'probe', overwrite=True)
		blob.delete_blob()
		if not self.retained_copies(probe, bucket):
			raise NotDescribed('the Azure store keeps a soft-delete policy but not the blobs it removes (an emulator without soft delete)')
		return 'soft-delete'

	def retained_copies(self, name, bucket=None, content=None):
		# A soft-deleted blob keeps its data but cannot be read without restoring it: its size stands in
		container = self.service().get_container_client(bucket or self.bucket)
		return len([b for b in container.list_blobs(name_starts_with=name, include=['deleted'])
			if b.name == name and b.deleted and (content is None or b.size == len(content))])

	def prefix(self):
		return self.spec.get('path_prefix', '')

	def write_token(self, bucket=None):
		return 'PUT+%s/%s/' % (self.prefix(), bucket or self.bucket)

	def delete_token(self, name, bucket=None):
		return 'DELETE+%s/%s/%s' % (self.prefix(), bucket or self.bucket, quote(name, safe='/'))

	def list_token(self, bucket=None):
		return 'GET+%s/%s?restype=container&comp=list' % (self.prefix(), bucket or self.bucket)


class GcsStore(Store):
	provider_agent = 'gcloud-python'

	def url(self, path):
		return self.spec['endpoint'].rstrip('/') + path

	def call(self, method, path, **kw):
		import requests
		return requests.request(method, self.url(path), timeout=30, **kw)

	def present(self, name, bucket=None):
		r = self.call('GET', '/storage/v1/b/%s/o/%s' % (bucket or self.bucket, quote(name, safe='')))
		if r.status_code == 200:
			return True
		if r.status_code == 404:
			return False
		r.raise_for_status()
		raise AssertionError('the store answered %s for %s' % (r.status_code, name))

	def put(self, name, body, bucket=None):
		r = self.call('POST', '/upload/storage/v1/b/%s/o' % (bucket or self.bucket), params={'uploadType': 'media', 'name': name}, data=body)
		r.raise_for_status()

	def create(self, bucket):
		r = self.call('POST', '/storage/v1/b', params={'project': self.spec.get('project', 'ftests')}, json={'name': bucket})
		if r.status_code not in (200, 409):
			r.raise_for_status()

	def copy(self, names, bucket):
		for n in names:
			r = self.call('POST', '/storage/v1/b/%s/o/%s/copyTo/b/%s/o/%s' % (self.bucket, quote(n, safe=''), bucket, quote(n, safe='')))
			r.raise_for_status()

	def enable_retention(self, bucket):
		r = self.call('PATCH', '/storage/v1/b/%s' % bucket, json={'versioning': {'enabled': True}})
		if r.status_code >= 400 or not (r.json().get('versioning') or {}).get('enabled'):
			raise NotDescribed('the GCS store does not keep object versioning (an emulator without it)')
		return 'versioning'

	def retained_copies(self, name, bucket=None, content=None):
		bucket = bucket or self.bucket
		r = self.call('GET', '/storage/v1/b/%s/o' % bucket, params={'prefix': name, 'versions': 'true'})
		r.raise_for_status()
		kept = [i for i in r.json().get('items', []) if i['name'] == name and i.get('timeDeleted')]
		if content is None:
			return len(kept)
		return len([i for i in kept if self.call('GET', '/storage/v1/b/%s/o/%s' % (bucket, quote(name, safe='')),
			params={'alt': 'media', 'generation': i['generation']}).content == content])

	def write_token(self, bucket=None):
		return 'POST+/upload/storage/v1/b/%s/o' % (bucket or self.bucket)

	def delete_token(self, name, bucket=None):
		return 'DELETE+/storage/v1/b/%s/o/%s' % (bucket or self.bucket, quote(name, safe=''))

	def list_token(self, bucket=None):
		return 'GET+/storage/v1/b/%s/o?' % (bucket or self.bucket)


def store_of(spec):
	kinds = {'s3': S3Store, 'azure': AzureStore, 'gcs': GcsStore}
	if not spec or spec.get('kind') not in kinds:
		raise NotDescribed('the store is not described, or of a kind the tests do not know: %r' % (spec or {}).get('kind'))
	return kinds[spec['kind']](spec)
