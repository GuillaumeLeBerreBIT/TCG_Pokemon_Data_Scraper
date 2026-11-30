import os
from datetime import datetime

from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

from app.upload_metadata import proposed_text, split_artist_song, split_expansion_full_name
from auth.google_auth import GoogleAuth

class UploadContentYouTube:
    
    def __init__(self, video_path='', set_expansion='', artist_song='', card_count=15, *,
                 title=None, description=None):

        self.title = title
        self.description = description
        self.video_path = video_path
        self.artist_song = artist_song
        self.set_expansion = set_expansion
        self.card_count = card_count
        
        self.UPLOAD_SCOPE = [
            "https://www.googleapis.com/auth/youtube.upload",
            "https://www.googleapis.com/auth/youtube.readonly",
        ]
        self.API_SERVICE_NAME = "youtube"   
        self.API_VERSION = "v3"
        BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        self.CLIENTS_SECRETS_FILE = os.path.join(BASE_DIR, 'token', 'client_secret.json')
        self.TOKEN_PICKLE_FILE = os.path.join(BASE_DIR, 'token', 'token.youtube.pickle')
        
        self.CREDENTIALS = GoogleAuth.get_credentials(self.TOKEN_PICKLE_FILE, self.UPLOAD_SCOPE,
                                                      instance='YOUTUBE')
        
        self.tags = [
            'pokemon', 'pokemontcg', 'pokemoncards', 'tcg', 'top10',
            'pokemonshorts', 'pokemoncollector', 'pokemoncommunity',
            'rarepokemon', 'cardprices', 'pokemonmarket', 'pokemonpulls',
            'tcgcommunity', 'pokemonpack', 'secretrare',
        ]
    
    split_artist_song = staticmethod(split_artist_song)
    split_expansion_full_name = staticmethod(split_expansion_full_name)

    def authenticate_youtube(self):
        
        return build(self.API_SERVICE_NAME, self.API_VERSION, credentials=self.CREDENTIALS)
    
    def _upload_text(self):
        if self.title is not None and self.description is not None:
            return self.title, self.description
        title, description = proposed_text(self.set_expansion, self.artist_song,
                                          self.card_count, datetime.now())
        return (title if self.title is None else self.title,
                description if self.description is None else self.description)

    def video_title(self):
        return self._upload_text()[0]

    def initialize_upload(self, youtube):
        title, description = self._upload_text()
        body=dict(
            snippet=dict(
                title=title,
                description=description,
                tags=self.tags,
                categoryId="22"
            ),
            status=dict(
                privacyStatus='public',
                madeForKids=False
            )
        )
        
        request = youtube.videos().insert(
            part=','.join(body.keys()),
            body=body,
            media_body=MediaFileUpload(self.video_path, chunksize=-1)
        )
        
        response = request.execute()
        return response
    
    def upload_to_yt(self):
        
        youtube = self.authenticate_youtube()
        try:
            result = self.initialize_upload(youtube)
            print('Upload succesfully completed.')
            return result
        except Exception as e:
            
            raise RuntimeError(f'YouTube upload failed: {e}') from e
        
    def list_channels(self):
        youtube = self.authenticate_youtube()
        
        channels = youtube.channels().list(part="snippet", mine=True).execute()
        for c in channels.get('items', []):
            print(c['id'], c['snippet']['title'])
            

if __name__ == '__main__':
    
    upload_content = UploadContentYouTube()
    upload_content.list_channels()
    